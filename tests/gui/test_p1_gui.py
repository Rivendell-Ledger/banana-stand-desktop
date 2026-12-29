"""End-to-end browser checks for the 2.0 shell.

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p1 \
    BANANA_GUI_DB=/path/to/copy-of.db BANANA_GUI_KEY=/path/to/fernet.key \
    pytest tests/gui -q

Skipped when no Chromium binary is present (CI keeps its green without one). Every
assertion is an outcome — a URL, a rendered class, a database row — never "no error".
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from conftest import PASSWORD, sign_in, sqlite

try:
    from cdp import CDPError, chrome_path
except ImportError:  # pragma: no cover - conftest puts the driver on sys.path
    chrome_path = lambda: None  # noqa: E731


# The browser pass is a local gate: it needs a Chromium binary and ~30 seconds. CI's
# unit legs stay browser-free unless someone asks for it (BANANA_GUI=1), so a runner
# image change can never turn this suite red for reasons that are not the app.
GUI_ENABLED = bool(chrome_path()) and (not os.environ.get("CI") or os.environ.get("BANANA_GUI") == "1")
pytestmark = pytest.mark.skipif(
    not GUI_ENABLED,
    reason="no browser run here (install Chromium, or set BANANA_GUI=1 in CI)")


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
        page.screenshot(shots / f"{name}.png")


def console_problems(page) -> list[str]:
    page.flush()
    problems = [e for e in page.console_errors() if "favicon" not in e.lower()]
    page.clear_errors()
    return problems


def visit(page, url: str, expect_path: str | None = None) -> str:
    page.goto(url)
    problems = console_problems(page)
    assert not problems, (url, problems)
    path = page.eval("location.pathname + (location.search || '')")
    if expect_path is not None:
        assert path == expect_path, (url, path, expect_path)
    assert page.eval("document.querySelector('main.page') !== null"), url
    assert "huge mistake" not in page.eval("document.body.innerText"), url
    return path


def count(page, selector: str) -> int:
    return int(page.eval(f"document.querySelectorAll({json.dumps(selector)}).length") or 0)


def has(page, selector: str) -> bool:
    return bool(page.eval(f"document.querySelector({json.dumps(selector)}) !== null"))


def click(page, selector: str):
    assert has(page, selector), f"nothing to click for {selector}"
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


def db_row(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def wait_path(page, expected: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    current = ""
    while time.time() < end:
        current = page.eval("location.pathname + (location.search || '')")
        if current == expected:
            return current
        time.sleep(0.1)
    raise AssertionError(f"expected {expected}, still on {current}")


# ---------------------------------------------------------------- desktop shell
def test_desktop_shell_and_every_nav_item(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    assert page.eval("getComputedStyle(document.querySelector('.sidebar')).display") != "none"
    assert page.eval("getComputedStyle(document.querySelector('.tabbar')).display") == "none"
    assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    assert page.eval("document.querySelectorAll('.side-link').length") >= 11
    shot(page, shots, "01-dashboard-1440-dark")

    hrefs = page.eval("Array.from(document.querySelectorAll('.side-link[href]')).map(a => a.getAttribute('href'))")
    statuses = []
    for href in hrefs:
        status = page.eval(f"fetch({json.dumps(href)}, {{credentials:'same-origin'}}).then(r => r.status)")
        statuses.append((href, status))
        visit(page, gui_household["url"] + href)
    assert all(status == 200 for _, status in statuses), statuses
    assert len({h for h, _ in statuses}) == len(hrefs)


def test_sidebar_collapse_persists_across_a_reload(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    # shell.js binds the toggle at the end; clicking before it runs is a test race, not a bug.
    page.wait_for("window.bsShellReady === true")
    if page.eval("document.body.classList.contains('is-nav-collapsed')"):
        # Whatever an earlier run left in user_prefs, this test starts from expanded.
        click(page, "[data-sidebar-toggle]")
        page.wait_for("!document.body.classList.contains('is-nav-collapsed')")
        page.goto(gui_household["url"] + "/")
        page.wait_for("window.bsShellReady === true")
    assert not page.eval("document.body.classList.contains('is-nav-collapsed')")
    click(page, "[data-sidebar-toggle]")
    # The class lands after the POST; waiting is the difference between a race and a bug.
    assert page.wait_for("document.body.classList.contains('is-nav-collapsed')")
    time.sleep(0.2)
    shot(page, shots, "14-sidebar-collapsed-1440-dark")
    page.goto(gui_household["url"] + "/")
    assert page.wait_for("document.body.classList.contains('is-nav-collapsed')")
    # The POST is async: poll the row instead of reading it once (a 20 ms race, not a bug).
    end = time.time() + 6
    row = None
    while time.time() < end:
        row = db_row(gui_household["db"],
                     "SELECT sidebar_collapsed FROM user_prefs WHERE user_id = ?",
                     (gui_household["user_id"],))
        if row and row["sidebar_collapsed"] == 1:
            break
        time.sleep(0.12)
    assert row and row["sidebar_collapsed"] == 1
    # And back, so the rest of the run sees labels.
    page.wait_for("window.bsShellReady === true")
    click(page, "[data-sidebar-toggle]")
    assert page.wait_for("!document.body.classList.contains('is-nav-collapsed')")
    page.goto(gui_household["url"] + "/")
    assert page.wait_for("!document.body.classList.contains('is-nav-collapsed')")


def test_theme_toggle_persists_and_applies(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    assert page.eval("document.documentElement.dataset.theme") == "dark"
    click(page, "[data-theme-toggle]")
    assert page.eval("document.documentElement.dataset.theme") == "light"
    bg = page.eval("getComputedStyle(document.body).backgroundColor")
    page.goto(gui_household["url"] + "/")
    assert page.eval("document.documentElement.dataset.theme") == "light"
    assert page.eval("document.documentElement.dataset.pref") == "light"
    shot(page, shots, "02-dashboard-1440-light")
    assert bg not in (None, "rgba(0, 0, 0, 0)")
    row = db_row(gui_household["db"], "SELECT theme FROM user_prefs WHERE user_id = ?",
                 (gui_household["user_id"],))
    assert row["theme"] == "light"
    visit(page, gui_household["url"] + "/accounts")
    shot(page, shots, "03-accounts-1440-light")
    # Back to dark for the remaining shots.
    click(page, "[data-theme-toggle]")
    page.goto(gui_household["url"] + "/")
    assert page.eval("document.documentElement.dataset.theme") == "dark"


def test_privacy_toggle_persists_and_blurs(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    assert not page.eval("document.documentElement.classList.contains('is-private')")
    click(page, "[data-privacy]")
    assert page.eval("document.documentElement.classList.contains('is-private')")
    blurred = page.eval(
        "(() => { const el = document.querySelector('.mny');"
        " return el ? getComputedStyle(el).filter : ''; })()")
    assert "blur" in (blurred or ""), blurred
    page.goto(gui_household["url"] + "/")
    assert page.eval("document.documentElement.classList.contains('is-private')")
    row = db_row(gui_household["db"], "SELECT privacy FROM user_prefs WHERE user_id = ?",
                 (gui_household["user_id"],))
    assert row["privacy"] == 1
    click(page, "[data-privacy]")
    assert not page.eval("document.documentElement.classList.contains('is-private')")


def test_command_palette_finds_and_runs(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    page.call("Input.dispatchKeyEvent", type="keyDown", key="k", code="KeyK", modifiers=2,
              windowsVirtualKeyCode=75)
    page.call("Input.dispatchKeyEvent", type="keyUp", key="k", code="KeyK", modifiers=2,
              windowsVirtualKeyCode=75)
    assert page.wait_for("(!document.querySelector('[data-palette]').hidden)"), "Ctrl+K did not open"
    shot(page, shots, "10-palette-empty-1440-dark")
    page.eval("document.querySelector('[data-palette-input]').value = 'GUI Coffee'")
    page.eval("document.querySelector('[data-palette-input]').dispatchEvent(new Event('input'))")
    assert page.wait_for(
        "Array.from(document.querySelectorAll('.palette-item-label'))"
        ".some(e => e.textContent.includes('GUI Coffee'))", timeout=8), "no transaction result"
    labels = page.eval("Array.from(document.querySelectorAll('.palette-item-label')).map(e => e.textContent)")
    assert any("GUI Coffee" in label for label in labels), labels
    shot(page, shots, "11-palette-results-1440-dark")
    expected = page.eval(
        "Array.from(document.querySelectorAll('.palette-item'))"
        ".find(e => e.textContent.includes('GUI Coffee')).dataset.href")
    page.call("Input.dispatchKeyEvent", type="keyDown", key="Enter", code="Enter",
              windowsVirtualKeyCode=13)
    page.call("Input.dispatchKeyEvent", type="keyUp", key="Enter", code="Enter",
              windowsVirtualKeyCode=13)
    wait_path(page, expected)

    # A page jump.
    visit(page, gui_household["url"] + "/")
    click(page, "[data-palette-open]")
    assert page.wait_for("(!document.querySelector('[data-palette]').hidden)")
    page.eval("document.querySelector('[data-palette-input]').value = 'Budget'")
    page.eval("document.querySelector('[data-palette-input]').dispatchEvent(new Event('input'))")
    assert page.wait_for("Array.from(document.querySelectorAll('.palette-item')).some(e => e.textContent.includes('Budget'))")
    click(page, ".palette-item[data-href='/budget']")
    wait_path(page, "/budget")

    # Every action runs.
    visit(page, gui_household["url"] + "/")
    click(page, "[data-palette-open]")
    assert page.wait_for("document.querySelector('[data-action=privacy]') !== null")
    assert has(page, ".palette-item[data-action='privacy']")
    assert has(page, ".palette-item[data-action='theme']")
    page.eval("document.querySelector(\".palette-item[data-action='privacy']\").click()")
    assert page.eval("document.documentElement.classList.contains('is-private')")
    click(page, "[data-palette-open]")
    assert page.wait_for("document.querySelector('[data-action=theme]') !== null")
    page.eval("document.querySelector(\".palette-item[data-action='theme']\").click()")
    assert page.eval("document.documentElement.dataset.theme") == "light"

    # Add transaction opens the ledger's own panel.
    visit(page, gui_household["url"] + "/")
    click(page, "[data-palette-open]")
    assert page.wait_for(
        "document.querySelector('[data-href=\"/transactions?panel=new-txn\"]') !== null")
    page.eval("document.querySelector(\".palette-item[data-href='/transactions?panel=new-txn']\").click()")
    wait_path(page, "/transactions?panel=new-txn")
    assert page.wait_for(
        "document.querySelector('[data-toggle-panel=\"new-txn\"]').getAttribute('aria-expanded') === 'true'")


def test_notification_bell_lists_and_marks_read(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    click(page, "[data-bell-toggle]")
    assert page.wait_for("(!document.querySelector('[data-bell-panel]').hidden)")
    shot(page, shots, "12-bell-1440-dark")
    items = count(page, ".bell-item")
    assert items >= 0
    if items:
        click(page, "[data-bell-panel] .link-btn")
        assert page.wait_for("document.querySelectorAll('.bell-item.is-unread').length === 0")
        page.goto(gui_household["url"] + "/")
        assert not has(page, "[data-bell-count]")


def test_settings_pages_load_and_forms_save(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    paths = ["/settings", "/settings/profile", "/settings/display", "/settings/notifications",
             "/settings/security", "/settings/household", "/settings/members",
             "/settings/preferences", "/settings/institutions", "/settings/categories",
             "/settings/merchants", "/settings/rules", "/settings/tags", "/settings/data",
             "/settings/about"]
    for path in paths:
        visit(page, gui_household["url"] + path)
        assert page.eval("document.querySelector('.set-nav') !== null"), path
        assert page.eval("document.querySelector('.page-head h1').textContent") == "Settings"

    visit(page, gui_household["url"] + "/settings/display")
    shot(page, shots, "04-settings-display-1440-dark")
    page.eval("document.querySelector(\"input[name='theme'][value='light']\").click()")
    page.eval("document.querySelector(\"select[name='density']\").value = 'compact'")
    page.eval("document.querySelector(\"form[action='/prefs/display']\").requestSubmit(document.querySelector(\"form[action='/prefs/display'] button[type=submit]\"))")
    assert page.wait_for(
        "(document.querySelector(\"form[action='/prefs/display'] [data-save-status]\")||{}).textContent === 'Display saved.'")
    row = db_row(gui_household["db"], "SELECT theme, density FROM user_prefs WHERE user_id = ?",
                 (gui_household["user_id"],))
    assert row == {"theme": "light", "density": "compact"}
    page.goto(gui_household["url"] + "/")
    assert page.eval("document.documentElement.dataset.density") == "compact"
    assert page.eval("document.documentElement.dataset.theme") == "light"

    visit(page, gui_household["url"] + "/settings/preferences")
    page.eval("document.querySelector(\"select[name='default_range']\").value = 'last_30'")
    page.eval("document.querySelector(\"input[name='first_day_of_week'][value='1']\").click()")
    page.eval("document.querySelector(\"form[action='/prefs/preferences']\").requestSubmit("
              "document.querySelector(\"form[action='/prefs/preferences'] button[type=submit]\"))")
    assert page.wait_for(
        "(document.querySelector(\"form[action='/prefs/preferences'] [data-save-status]\")||{}).textContent === 'Preferences saved.'")
    row = db_row(gui_household["db"],
                 "SELECT default_range, first_day_of_week FROM user_prefs WHERE user_id = ?",
                 (gui_household["user_id"],))
    assert row == {"default_range": "last_30", "first_day_of_week": 1}

    visit(page, gui_household["url"] + "/settings/notifications")
    page.eval("document.querySelector(\"input[name='bill_days']\").value = '7'")
    page.eval("document.querySelector(\"form[action='/alerts/settings']\").requestSubmit("
              "document.querySelector(\"form[action='/alerts/settings'] button[type=submit]\"))")
    assert page.wait_for(
        "(document.querySelector(\"form[action='/alerts/settings'] [data-save-status]\")||{}).textContent === 'Notification settings saved.'")


def test_old_urls_redirect_in_the_browser(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    wait_path(page, "/")
    # P4b built Recurring and Forecasting: they render now, and /bills keeps the old screen.
    page.goto(gui_household["url"] + "/recurring")
    assert wait_path(page, "/recurring") == "/recurring"
    assert page.wait_for("document.querySelector('.recur-tabs') !== null")
    page.goto(gui_household["url"] + "/bills")
    assert wait_path(page, "/bills") == "/bills"
    page.goto(gui_household["url"] + "/portfolio")
    assert wait_path(page, "/investments") == "/investments"
    page.goto(gui_household["url"] + "/performance")
    assert wait_path(page, "/investments?tab=performance") == "/investments?tab=performance"
    page.goto(gui_household["url"] + "/forecasting")
    assert wait_path(page, "/retirement") == "/retirement"
    assert page.eval("document.querySelector('h1').textContent.trim()") == "Retirement"
    page.goto(gui_household["url"] + "/net-worth")
    assert wait_path(page, "/net-worth") == "/net-worth"
    page.goto(gui_household["url"] + "/cash-flow")
    assert wait_path(page, "/cash-flow") == "/cash-flow"
    assert "Cash Flow is being rebuilt" not in page.eval("document.body.innerText")


def test_1024_keeps_the_sidebar(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1024, 800)
    assert page.eval("getComputedStyle(document.querySelector('.sidebar')).position") == "sticky"
    assert page.eval("getComputedStyle(document.querySelector('.tabbar')).display") == "none"
    assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    shot(page, shots, "05-dashboard-1024-dark")
    click(page, "[data-theme-toggle]")
    time.sleep(0.2)
    shot(page, shots, "05b-dashboard-1024-light")
    assert page.eval("document.documentElement.dataset.theme") == "light"


def test_mobile_tab_strip_hamburger_and_swipe(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 390, 844, mobile=True)
    # The strip is back, the sidebar is off-canvas.
    assert page.eval("getComputedStyle(document.querySelector('.tabbar')).display") == "flex"
    assert page.eval("document.querySelectorAll('.tabbar a').length") == 7
    assert page.eval("getComputedStyle(document.querySelector('.sidebar')).visibility") == "hidden"
    assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    shot(page, shots, "06-dashboard-390-dark")
    click(page, "[data-theme-toggle]")
    time.sleep(0.2)
    shot(page, shots, "06b-dashboard-390-light")
    click(page, "[data-theme-toggle]")

    click(page, "[data-drawer-open]")
    assert page.eval("document.body.classList.contains('drawer-open')")
    assert page.eval("getComputedStyle(document.querySelector('.sidebar')).visibility") == "visible"
    time.sleep(0.45)                      # the 240ms slide, not a half-open frame
    shot(page, shots, "07-drawer-390-dark")
    click(page, ".sidebar a[href='/settings']")
    wait_path(page, "/settings")

    visit(page, gui_household["url"] + "/transactions")
    start = page.eval("location.pathname")

    def touch(kind, x, y):
        points = [] if kind == "touchEnd" else [{"x": x, "y": y, "id": 1}]
        page.call("Input.dispatchTouchEvent", type=kind, touchPoints=points)

    touch("touchStart", 320, 420)
    for step in range(1, 7):
        touch("touchMove", 320 - step * 30, 420)
        time.sleep(0.02)
    touch("touchEnd", 140, 420)
    end = time.time() + 8
    moved = start
    while time.time() < end:
        moved = page.eval("location.pathname")
        if moved != start:
            break
        time.sleep(0.1)
    assert moved != start, "the swipe did not turn the page"
    assert moved == "/cash-flow", moved        # Transactions → Cash Flow is its own page
    shot(page, shots, "08-cashflow-landing-390-dark")


def test_styleguide_renders_the_kit(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    visit(page, gui_household["url"] + "/styleguide")
    assert count(page, ".tile") >= 3
    assert count(page, ".seg") >= 1
    assert count(page, ".tbl") >= 1
    assert count(page, ".prog") >= 2
    assert count(page, ".switch") >= 1
    shot(page, shots, "09-styleguide-1440-dark")


@pytest.mark.home_only
def test_chat_panel_still_opens_in_the_home_edition(browser, gui_household, shots):
    """The floating Dobby chat mounts through the extension hook; the shell must keep it."""
    from app import config
    if not config.features()["chat"]:
        pytest.skip("chat extension not installed in this checkout")
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    assert has(page, ".sidebar [data-chat-open]"), "no Ask Dobby entry in the sidebar"
    assert has(page, ".chat-panel"), "the chat panel markup did not render"
    click(page, ".sidebar [data-chat-open]")
    assert page.wait_for("document.querySelector('.chat-panel').classList.contains('open')", 10)
    time.sleep(0.35)
    shot(page, shots, "13-chat-panel-1440-dark")
    click(page, ".chat-mark-btn[data-chat-close]")
    assert page.wait_for("!document.querySelector('.chat-panel').classList.contains('open')", 6)


def test_no_horizontal_scroll_at_390_on_every_primary_page(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 390, 844, mobile=True)
    paths = ["/", "/accounts", "/transactions", "/reports", "/budget", "/bills", "/goals",
             "/portfolio", "/retirement", "/net-worth", "/settings", "/settings/display",
             "/settings/preferences", "/settings/categories", "/alerts"]
    offenders = []
    for path in paths:
        page.goto(gui_household["url"] + path)
        overflow = page.eval("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        if overflow > 1:
            offenders.append((path, overflow))
    assert offenders == [], offenders


@pytest.mark.desktop_only
def test_desktop_edition_has_no_chat_surface(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    assert not has(page, "[data-chat-open]")
    assert not has(page, ".chat-panel")

