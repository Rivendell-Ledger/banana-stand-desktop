"""Browser checks for 2.0.2's estimated net worth history.

The line before the first real snapshot is derived from account balances, so it must
read as an estimate and must be removable:

* the estimated prefix is a separate polyline with a dash pattern, and the solid line
  starts where the estimate ends;
* the legend names it, and the drag readout says "estimated" on those points;
* the switch hides the dashed prefix, restores the solid line to real snapshots only
  and moves the axis' start label back to the first snapshot;
* both editions, light and dark, 1440 and 390, never overflow the page.

Run with:
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p9_gui.py -q
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from conftest import sign_in

try:
    from cdp import chrome_path
except ImportError:  # pragma: no cover
    chrome_path = lambda: None  # noqa: E731

GUI_ENABLED = bool(chrome_path()) and (not os.environ.get("CI") or os.environ.get("BANANA_GUI") == "1")
pytestmark = pytest.mark.skipif(
    not GUI_ENABLED,
    reason="no browser run here (install Chromium, or set BANANA_GUI=1 in CI)")

CURRENT = "location.pathname + (location.search || '')"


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
        # A capture during a transition reads as a transparent panel; let it settle.
        time.sleep(0.35)
        page.screenshot(shots / f"{name}.png")


def goto(page, base: str, path: str, expected: str | None = None):
    page.goto(base + path)
    want = expected or path
    end = time.time() + 8
    while time.time() < end:
        if page.eval("document.readyState") == "complete" and page.eval(CURRENT) == want:
            return want
        time.sleep(0.1)
    raise AssertionError(f"{path} did not settle on {want} (on {page.eval(CURRENT)})")


def set_theme(db, user_id: int, theme: str) -> None:
    """The app's theme is a `user_prefs` row, not a media query."""
    conn = sqlite3.connect(db, timeout=10)
    conn.execute("INSERT INTO user_prefs(user_id, updated_at) VALUES (?, datetime('now'))"
                 " ON CONFLICT(user_id) DO NOTHING", (user_id,))
    conn.execute("UPDATE user_prefs SET theme = ? WHERE user_id = ?", (theme, user_id))
    conn.commit()
    conn.close()


def state(page) -> dict:
    return page.eval("""(() => {
      const card = document.querySelector('[data-chart][data-estimated]');
      const est = card && card.querySelector('[data-est-line]');
      const real = card && card.querySelector('[data-real-line]');
      const legend = document.querySelector('[data-est-legend]');
      const axis = document.querySelector('[data-axis-start]');
      const toggle = document.querySelector('[data-estimated-toggle]');
      if (!card) return {found: false};
      return {
        found: true,
        bg: getComputedStyle(document.body).backgroundColor,
        toggle: !!toggle, checked: !!(toggle && toggle.checked),
        estShown: !!est && est.style.display !== 'none' && est.getBoundingClientRect().width > 0,
        dash: est ? getComputedStyle(est).strokeDasharray : '',
        estStroke: est ? getComputedStyle(est).stroke : '',
        solidStroke: real ? getComputedStyle(real).stroke : '',
        estFirstX: est ? Number((est.getAttribute('points') || '').split(' ')[0].split(',')[0]) : null,
        realFirstX: real ? Number((real.getAttribute('points') || '').split(' ')[0].split(',')[0]) : null,
        realIsRealOnly: !!(real && real.getAttribute('points') === real.dataset.off),
        legendShown: !!legend && !legend.hidden,
        legendText: legend ? legend.textContent.trim() : '',
        axis: axis ? axis.textContent.trim() : '',
        mode: card.dataset.estimated,
        overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    })()""")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_estimated_segment_and_switch(gui_household, gui_server, browser, shots, theme):
    base = gui_household["url"]
    page = browser.page
    set_theme(gui_household["db"], gui_household["user_id"], theme)
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/net-worth?range=all")
    page.clear_errors()

    s = state(page)
    assert s["found"], "the net worth chart did not render"
    if theme == "dark":
        channels = [int(n) for n in s["bg"].strip("rgb()").split(",")[:3]]
        assert sum(channels) / 3 < 128, f"dark theme did not paint ({s['bg']})"
    assert s["toggle"], "no show/hide switch"
    assert s["checked"], "the estimate should be shown by default"
    assert s["estShown"], "the dashed prefix is not visible"
    assert s["dash"] not in ("", "none"), f"estimated line is not dashed ({s['dash']})"
    assert s["estStroke"] != s["solidStroke"], "estimate and snapshots share one colour"
    assert s["estFirstX"] < s["realFirstX"], "the estimate must come before the snapshots"
    assert s["legendShown"] and "untracked assets held flat" in s["legendText"].lower()
    assert s["mode"] == "on"
    assert s["overflow"] <= 0, f"page overflows by {s['overflow']}px at 1440"
    shot(page, shots, f"p9-networth-{theme}-1440-estimated")

    # The drag readout names an estimated point.
    box = page.eval("""(() => {
      const r = document.querySelector('.chart-plot').getBoundingClientRect();
      return {x: r.left + r.width * 0.1, y: r.top + r.height / 2};
    })()""")
    page.call("Input.dispatchMouseEvent", type="mousePressed", x=box["x"], y=box["y"],
              button="left", clickCount=1)
    page.call("Input.dispatchMouseEvent", type="mouseReleased", x=box["x"], y=box["y"],
              button="left", clickCount=1)
    readout = page.eval("document.querySelector('[data-readout]').textContent")
    assert "estimated" in readout.lower(), readout

    # Switch it off: the dashed prefix goes, the solid line is the real series, the
    # axis starts at the first snapshot.
    page.eval("document.querySelector('[data-estimated-toggle]').click()")
    page.wait_for("document.querySelector('[data-chart][data-estimated]').dataset.estimated === 'off'")
    off = state(page)
    assert not off["estShown"], "the dashed prefix is still drawn"
    assert off["realIsRealOnly"], "the solid line still starts at an estimated point"
    assert not off["legendShown"], "the legend still explains a line that is hidden"
    assert off["axis"] != s["axis"], "the axis still claims the estimated start"
    assert off["overflow"] <= 0
    shot(page, shots, f"p9-networth-{theme}-1440-hidden")

    page.eval("document.querySelector('[data-estimated-toggle]').click()")
    page.wait_for("document.querySelector('[data-chart][data-estimated]').dataset.estimated === 'on'")
    back = state(page)
    assert back["estShown"] and back["axis"] == s["axis"]
    assert not page.console_errors(), page.console_errors()


def test_estimated_segment_on_a_phone(gui_household, gui_server, browser, shots):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 390, 844, mobile=True)
    goto(page, base, "/net-worth?range=all")
    s = state(page)
    assert s["found"] and s["estShown"] and s["toggle"]
    assert s["overflow"] <= 0, f"page overflows by {s['overflow']}px at 390"
    # The switch has to be reachable and actually toggle at this width.
    page.eval("document.querySelector('[data-estimated-toggle]').click()")
    page.wait_for("document.querySelector('[data-chart][data-estimated]').dataset.estimated === 'off'")
    assert state(page)["overflow"] <= 0
    shot(page, shots, "p9-networth-phone-390-hidden")
    assert not page.console_errors(), page.console_errors()
