"""Browser checks for P5: the dashboard card grid (customize, drag, resize, hide, reset,
persistence in the DB and across a second session), the needs-attention tray, the month
recap, notification settings and the keyboard map.

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p5 \\
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p5_gui.py -q

Every seeded row is synthetic (`GUI …`), written into the throwaway copy. Assertions are
outcomes: a rendered control, a saved row, a URL, the same number as the source page.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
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

CARD_ORDER = ["networth", "spending", "budget", "recent", "cashflow", "investments",
              "recurring", "goals", "accounts_health", "review", "recap", "retirement",
              "chat"]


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


@pytest.fixture(autouse=True)
def clean_dashboard(gui_household):
    """Each test starts from the default grid and an empty tray/notification history."""
    with sqlite(gui_household["db"]) as conn:
        conn.execute("DELETE FROM dashboard_layout WHERE user_id = ?", (gui_household["user_id"],))
        conn.execute("DELETE FROM tray_state WHERE user_id = ?", (gui_household["user_id"],))
        conn.execute("DELETE FROM notification_log WHERE household_id = ?",
                     (gui_household["household_id"],))
        conn.execute("DELETE FROM settings WHERE household_id = ? AND key = 'notify_prefs'",
                     (gui_household["household_id"],))
        conn.execute("DELETE FROM transactions WHERE household_id = ? AND merchant LIKE 'GUI P5 %'",
                     (gui_household["household_id"],))
        conn.commit()
    yield


def db_all(db: Path, sql: str, params: tuple = ()):
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def db_one(db: Path, sql: str, params: tuple = ()):
    rows = db_all(db, sql, params)
    return rows[0] if rows else None


def expected(page) -> list[str]:
    """The registry the running edition renders (desktop has no chat entry)."""
    has_chat = page.eval("document.querySelector('[data-card=\"chat\"]') !== null")
    return list(CARD_ORDER) if has_chat else CARD_ORDER[:-1]


def cards(page) -> list[str]:
    return list(page.eval(
        "Array.from(document.querySelectorAll('[data-card]'))"
        ".filter((c) => !c.hidden).map((c) => c.dataset.card)") or [])


def text(page, selector: str) -> str:
    return str(page.eval(
        f"(document.querySelector({json.dumps(selector)}) || {{}}).textContent || ''")).strip()



def open_customize(page, household):
    """2.0.2 moved Customize out of the dashboard header into Settings › Dashboard."""
    page.goto(household["url"] + "/settings/dashboard")
    page.wait_for("document.querySelector('[data-customize-link]') !== null")
    page.eval("document.querySelector('[data-customize-link]').click()")
    page.wait_for("location.search.includes('customize=1')")
    page.wait_for("document.querySelector('[data-customize-done]') !== null")


def click(page, selector: str):
    assert page.eval(f"document.querySelector({json.dumps(selector)}) !== null"), selector
    page.eval(f"document.querySelector({json.dumps(selector)}).click()")


def press(page, key: str, code: str | None = None):
    page.call("Input.dispatchKeyEvent", type="keyDown", key=key, text=key if len(key) == 1 else "",
              windowsVirtualKeyCode=ord(key.upper()) if len(key) == 1 else 0)
    page.call("Input.dispatchKeyEvent", type="keyUp", key=key,
              windowsVirtualKeyCode=ord(key.upper()) if len(key) == 1 else 0)


def drag(page, source: str, target: str):
    """A real pointer drag from a card's handle to another card, in viewport coordinates."""
    box = page.eval("""(() => { const h = document.querySelector(%s);
        h.scrollIntoView({block: 'center'}); const r = h.getBoundingClientRect();
        return [r.left + r.width / 2, r.top + r.height / 2]; })()"""
                    % json.dumps(source))
    dest = page.eval("""(() => { const c = document.querySelector(%s);
        const r = c.getBoundingClientRect();
        return [r.left + r.width / 2, r.top + Math.min(24, r.height / 3)]; })()"""
                     % json.dumps(target))
    page.call("Input.dispatchMouseEvent", type="mousePressed", x=box[0], y=box[1],
              button="left", clickCount=1)
    for i in range(1, 9):
        page.call("Input.dispatchMouseEvent", type="mouseMoved",
                  x=box[0] + (dest[0] - box[0]) * i / 8,
                  y=box[1] + (dest[1] - box[1]) * i / 8, button="left")
        time.sleep(0.04)
    page.call("Input.dispatchMouseEvent", type="mouseReleased", x=dest[0], y=dest[1],
              button="left", clickCount=1)


def money_of(value: str) -> int:
    clean = re.sub(r"[^0-9.\-]", "", value.replace("\u2212", "-"))
    return round(float(clean or 0) * 100)


def open_dashboard(browser, household, width=1440, dark=True):
    page = browser.page
    sign_in(page, household, width, 1000, mobile=width < 720)
    page.goto(household["url"] + "/")
    assert page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    want = "dark" if dark else "light"
    page.eval("""(() => { if (document.documentElement.dataset.theme !== %s) {
        const t = document.querySelector('[data-theme-toggle]'); if (t) t.click(); }
        return true; })()""" % json.dumps(want))
    page.wait_for(f"document.documentElement.dataset.theme === {json.dumps(want)}")
    return page


# ---------------------------------------------------------------- layouts
@pytest.mark.parametrize("width", [1440, 1024, 390])
@pytest.mark.parametrize("dark", [True, False])
def test_dashboard_renders_every_width_without_overflow(browser, gui_household, shots,
                                                        width, dark):
    page = open_dashboard(browser, gui_household, width, dark)
    assert cards(page) == expected(page)
    assert page.eval("document.documentElement.scrollWidth === "
                     "document.documentElement.clientWidth")
    if width == 390:
        cols = page.eval("""(() => { const c = document.querySelector('[data-card="networth"]');
            return getComputedStyle(c).gridColumnStart; })()""")
        assert cols == "span 12"
    # The old Home content is still reachable, as cards.
    page_text = page.eval("document.body.innerText")
    for phrase in ("net worth", "this month", "coming up", "your month in money"):
        assert phrase in page_text.lower(), phrase
    shot(page, shots, f"dashboard-{width}-{'dark' if dark else 'light'}")
    assert console_problems(page) == []


def test_privacy_mode_masks_every_card(browser, gui_household, shots):
    page = open_dashboard(browser, gui_household, 1440, True)
    click(page, "[data-privacy]")
    page.wait_for("document.documentElement.classList.contains('is-private')")
    blurred = page.eval("""(() => { const m = [...document.querySelectorAll('.dash-card .mny')];
        return m.length && m.every((el) => getComputedStyle(el).filter.includes('blur')); })()""")
    assert blurred, "a money figure stayed legible"
    charts = page.eval("""(() => { const c = [...document.querySelectorAll('.dash-card .dash-spark, .dash-card .dash-flow')];
        return c.length === 0 || c.every((el) => getComputedStyle(el).filter.includes('blur')); })()""")
    assert charts
    shot(page, shots, "dashboard-privacy")
    assert console_problems(page) == []


# ---------------------------------------------------------------- customize
def test_customize_drag_resize_hide_persists_across_reload_and_session(browser, gui_household,
                                                                      shots):
    page = open_dashboard(browser, gui_household, 1440, True)
    open_customize(page, gui_household)
    page.wait_for("document.querySelector('[data-editbar]').hidden === false")
    shot(page, shots, "dashboard-customize")

    # resize + hide, each saved immediately
    click(page, '[data-card="cashflow"] [data-size-set="m"]')
    click(page, '[data-card="goals"] [data-card-hide]')
    page.wait_for("document.querySelector('[data-card=\"goals\"]').hidden === true")

    # drag spending above net worth (real pointer events, like a hand)
    drag(page, '[data-card="spending"] [data-drag-handle]', '[data-card="networth"]')
    time.sleep(0.9)
    order = cards(page)
    assert order.index("spending") < order.index("networth")

    row = db_one(gui_household["db"],
                 "SELECT layout_json FROM dashboard_layout WHERE user_id = ?",
                 (gui_household["user_id"],))
    assert row, "the layout was never written to the database"
    saved = json.loads(row["layout_json"])
    assert saved[0]["key"] == "spending"
    assert next(c for c in saved if c["key"] == "cashflow")["size"] == "m"
    assert next(c for c in saved if c["key"] == "goals")["hidden"] == 1

    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    assert cards(page)[0] == "spending"
    assert "goals" not in cards(page)
    assert page.eval("""document.querySelector('[data-card="cashflow"]').dataset.size""") == "m"

    # A second browser session (new cookie, same user) reads the same arrangement.
    token = secrets.token_urlsafe(48)
    now = datetime.now(timezone.utc)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    with sqlite(gui_household["db"]) as conn:
        conn.execute(
            "INSERT INTO sessions(id, user_id, token_hash, created_at, last_seen_at, expires_at)"
            " VALUES (?,?,?,?,?,?)",
            (secrets.token_hex(16), gui_household["user_id"],
             hashlib.sha256(token.encode()).hexdigest(), iso(now), iso(now),
             iso(now + timedelta(days=1))))
        conn.commit()
    page.call("Network.setCookie", name="bs_session", value=token,
              url=gui_household["url"] + "/", path="/", httpOnly=True)
    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    assert cards(page)[0] == "spending"
    assert "goals" not in cards(page)
    assert console_problems(page) == []


def test_gallery_shows_a_hidden_card_and_reset_restores_default(browser, gui_household, shots):
    page = open_dashboard(browser, gui_household, 1440, True)
    open_customize(page, gui_household)
    click(page, '[data-card="review"] [data-card-hide]')
    page.wait_for("document.querySelector('[data-card=\"review\"]').hidden === true")
    click(page, "[data-gallery-toggle]")
    page.wait_for("document.querySelector('[data-gallery]').hidden === false")
    assert page.eval("""document.querySelector('[data-gallery-card="review"]').checked""") is False
    shot(page, shots, "dashboard-gallery")
    # Untick/tick is the show control; ticking it back restores the card and saves.
    click(page, '[data-gallery-card="review"]')
    page.wait_for("document.querySelector('[data-card=\"review\"]').hidden === false")

    click(page, "[data-reset-layout]")
    page.wait_for("document.querySelector('[data-reset-layout]') === null || true")
    time.sleep(0.8)
    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    assert cards(page) == expected(page)
    assert console_problems(page) == []


# ---------------------------------------------------------------- numbers + tray
def test_dashboard_numbers_equal_the_source_pages(browser, gui_household):
    page = open_dashboard(browser, gui_household, 1440, True)
    dash_net = money_of(text(page, "[data-networth-value]"))
    dash_spend = money_of(text(page, "[data-spend-value]"))

    page.goto(gui_household["url"] + "/accounts")
    page.wait_for("document.body.innerText.includes('Net worth')")
    accounts_text = page.eval("document.body.innerText")
    assert f"{abs(dash_net) / 100:,.2f}" in accounts_text

    page.goto(gui_household["url"] + "/cash-flow")
    page.wait_for("document.body.innerText.toLowerCase().includes('cash flow')")
    assert f"{dash_spend / 100:,.2f}" in page.eval("document.body.innerText")
    assert console_problems(page) == []


def test_tray_links_to_the_filtered_queue_and_dismiss_is_a_row(browser, gui_household):
    db = gui_household["db"]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with sqlite(db) as conn:
        conn.execute(
            "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,"
            " amount_cents, merchant, needs_review, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,1,?,?)",
            (gui_household["household_id"], gui_household["account_id"],
             datetime.now(timezone.utc).date().isoformat(),
             datetime.now(timezone.utc).date().isoformat(), -1234, "GUI P5 Review", now, now))
        conn.commit()
    page = open_dashboard(browser, gui_household, 1440, True)
    assert page.eval("document.querySelector('[data-tray-item=\"review\"]') !== null")
    count = int(text(page, '[data-tray-item="review"] .tray-label b'))
    href = page.eval("""document.querySelector('[data-tray-item="review"] .tray-link').getAttribute('href')""")
    assert href == "/transactions?needs_review=1"
    page.goto(gui_household["url"] + href)
    page.wait_for("document.querySelector('[data-txn-row]') !== null")
    rows = int(page.eval("document.querySelectorAll('[data-txn-row]').length"))
    # The ledger paginates (50 a page by default), so a queue longer than one page shows
    # a full page rather than every row; on a short history they are equal.
    assert rows == min(count, 50), "the tray count and the filtered page disagree"

    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-tray-item=\"review\"]') !== null")
    click(page, '[data-tray-item="review"] [data-tray-dismiss]')
    page.wait_for("document.querySelector('[data-tray-item=\"review\"]') === null")
    row = db_one(db, "SELECT state, signature FROM tray_state WHERE user_id = ? AND item_key = 'review'",
                 (gui_household["user_id"],))
    assert row and row["state"] == "dismissed"
    # The count moves: a dismissal of five must not hide six.
    with sqlite(db) as conn:
        conn.execute(
            "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,"
            " amount_cents, merchant, needs_review, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,1,?,?)",
            (gui_household["household_id"], gui_household["account_id"],
             datetime.now(timezone.utc).date().isoformat(),
             datetime.now(timezone.utc).date().isoformat(), -2222, "GUI P5 Review 2", now, now))
        conn.commit()
    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-tray-item=\"review\"]') !== null")
    assert int(text(page, '[data-tray-item="review"] .tray-label b')) == count + 1
    assert console_problems(page) == []


# ---------------------------------------------------------------- notifications + keys
def test_notification_settings_save_thresholds_in_cents(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 1000)
    page.goto(gui_household["url"] + "/settings/notifications")
    page.wait_for("document.querySelector('form[data-save]') !== null")
    shot(page, shots, "settings-notifications")
    page.eval("""(() => { const box = document.querySelector('input[name="deposit"]');
        if (!box.checked) box.click();
        const el = document.querySelector('input[name="deposit_min"]');
        el.value = '2500.00'; el.dispatchEvent(new Event('input', {bubbles: true}));
        return true; })()""")
    click(page, "form[data-save] button[type=submit]")
    page.wait_for("""document.querySelector('[data-save-status]').textContent.includes('saved')""")
    saved = db_one(gui_household["db"],
                   "SELECT value_json FROM settings WHERE household_id = ? AND key = 'notify_prefs'",
                   (gui_household["household_id"],))
    prefs = json.loads(saved["value_json"])
    assert prefs["deposit"] == 1
    assert prefs["deposit_min_cents"] == 250000 and isinstance(prefs["deposit_min_cents"], int)
    assert "in-app only" in page.eval("document.body.innerText").lower()
    assert console_problems(page) == []


def test_keyboard_map_goto_and_palette(browser, gui_household, shots):
    page = open_dashboard(browser, gui_household, 1440, True)
    press(page, "?")
    page.wait_for("document.querySelector('[data-shortcuts-panel]').hidden === false")
    shot(page, shots, "shortcuts")
    press(page, "Escape")
    page.wait_for("document.querySelector('[data-shortcuts-panel]').hidden === true")

    press(page, "g")
    press(page, "t")
    page.wait_for("location.pathname === '/transactions'", timeout=8)
    assert page.eval("location.pathname") == "/transactions"

    page.goto(gui_household["url"] + "/")
    page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    press(page, "/")
    page.wait_for("document.querySelector('[data-palette]') && !document.querySelector('[data-palette]').hidden")
    assert page.eval("document.activeElement && document.activeElement.dataset.paletteInput !== undefined")
    assert console_problems(page) == []
