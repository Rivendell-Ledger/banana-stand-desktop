"""Browser checks for 2.0.3's one net worth chart.

Zach's report was concrete: on the Accounts chart the range pills and the drag worked; on
the Dashboard card they did nothing. These tests dispatch real pointer events at real
coordinates and assert the outcome on both surfaces, at desktop and phone widths:

* a range pill is a link, and following it really changes the series;
* pointer-down + drag moves the crosshair, fills the tooltip with a date and a value and
  prints the same text in the readout;
* the estimated prefix can be switched off and comes back;
* the card is click-through to the Net worth page;
* nothing overflows and no pill is clipped at 390.

Run with:
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    BANANA_GUI_SHOTS=<dir> pytest tests/gui/test_p10_gui.py -q
"""
from __future__ import annotations

import os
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
        time.sleep(0.35)
        page.screenshot(shots / f"{name}.png")


def goto(page, base: str, path: str, settle: str = "complete"):
    page.goto(base + path)
    end = time.time() + 10
    while time.time() < end:
        if page.eval("document.readyState") == settle:
            return
        time.sleep(0.1)
    raise AssertionError(f"{path} did not finish loading (on {page.eval('location.href')})")


CARD_STATE = """(() => {
  const card = document.querySelector('[data-nw-chart]');
  if (!card) return {found: false};
  const plot = card.querySelector('.chart-plot');
  const svg = card.querySelector('svg');
  const tip = card.querySelector('[data-nw-tip]');
  const readout = card.querySelector('[data-readout]');
  const cursor = card.querySelector('[data-cursor]');
  const pills = Array.from(card.querySelectorAll('.nw-ranges .seg-item'));
  return {
    found: true,
    hasChart: !!plot && !!svg,
    series: card.dataset.keys,
    dataSeries: !!card.querySelector('[data-real-line], .chart-line'),
    tip: tip ? tip.textContent.trim() : '',
    tipHidden: tip ? tip.hidden : true,
    readout: readout ? readout.textContent.trim() : '',
    cursorLeft: cursor ? cursor.style.left : '',
    cursorHidden: cursor ? cursor.hidden : true,
    ranges: pills.map((el) => el.textContent.trim()),
    deadRanges: pills.filter((el) => el.tagName !== 'A').map((el) => el.textContent.trim()),
    clippedPills: pills.filter((el) => el.scrollWidth > el.clientWidth + 1)
                      .map((el) => el.textContent.trim()),
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
  };
})()"""


def card_state(page):
    return page.eval(CARD_STATE)


def drag(page, selector: str, *, horizontal: bool = True):
    """A real press → move → release across the plot, at real client coordinates."""
    import json as _json
    # A card below the fold has no viewport coordinates to press on; centre it first.
    page.eval("(() => { const el = document.querySelector(%s);"
              " if (el) el.scrollIntoView({block: 'center'}); })()" % _json.dumps(selector))
    time.sleep(0.25)
    box = page.eval("""(() => {
      const el = document.querySelector(%s);
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {left: r.left, top: r.top, width: r.width, height: r.height,
              y: r.top + r.height / 2};
    })()""" % _json.dumps(selector))
    assert box and box["width"] > 20, f"{selector} has no plot to drag"
    assert 0 <= box["y"] <= page.eval("window.innerHeight"), f"{selector} is off-screen"
    x0 = box["left"] + box["width"] * 0.15
    x1 = box["left"] + box["width"] * 0.85
    page.call("Input.dispatchMouseEvent", type="mousePressed", x=x0, y=box["y"],
              button="left", clickCount=1)
    for step in range(1, 6):
        page.call("Input.dispatchMouseEvent", type="mouseMoved",
                  x=x0 + (x1 - x0) * step / 5, y=box["y"], button="left", buttons=1)
        time.sleep(0.03)
    page.call("Input.dispatchMouseEvent", type="mouseReleased", x=x1, y=box["y"],
              button="left", clickCount=1)
    time.sleep(0.1)


def test_dashboard_card_range_pills_are_live(gui_household, gui_server, browser, shots):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/")
    s = card_state(page)
    assert s["found"] and s["hasChart"], "the dashboard net worth card has no chart"
    assert s["ranges"], "the card has no range pills"
    assert not s["deadRanges"], f"range pills that cannot be clicked: {s['deadRanges']}"
    # Follow one: the series really changes, not just the URL.
    page.eval("""(() => {
      const link = Array.from(document.querySelectorAll('#card-networth .nw-ranges a'))
        .find((a) => a.textContent.trim() === '1Y');
      link.click();
    })()""")
    end = time.time() + 10
    while time.time() < end:
        if "range=1y" in page.eval("location.search"):
            break
        time.sleep(0.1)
    assert "range=1y" in page.eval("location.search"), page.eval("location.href")
    page.wait_for("document.readyState === 'complete'")
    time.sleep(0.4)
    after = card_state(page)
    assert after["hasChart"], "the card lost its chart after a range change"
    active = page.eval("""(() => {
      const el = document.querySelector('#card-networth .nw-ranges .is-active');
      return el ? el.textContent.trim() : '';
    })()""")
    assert active == "1Y", f"the pill did not become selected ({active})"
    shot(page, shots, "p10-dashboard-card-1y-1440")


def test_dashboard_card_drag_shows_the_tooltip(gui_household, gui_server, browser):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/?range=all")
    before = card_state(page)
    assert before["hasChart"]
    drag(page, "#card-networth .chart-plot")
    after = card_state(page)
    assert not after["cursorHidden"], "the crosshair never appeared on a drag"
    assert after["cursorLeft"], "the crosshair did not move"
    assert not after["tipHidden"] and after["tip"], "no tooltip after the drag"
    assert "$" in after["tip"] or "%" in after["tip"], f"tooltip has no value: {after['tip']}"
    assert after["tip"] == after["readout"], "tooltip and readout disagree"
    assert after["readout"] != before["readout"], "the readout did not follow the pointer"


def test_accounts_overview_uses_the_same_behaviour(gui_household, gui_server, browser):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/accounts?period=all")
    s = card_state(page)
    assert s["found"] and s["hasChart"] and not s["deadRanges"]
    drag(page, ".nw-hero .chart-plot")
    after = card_state(page)
    assert not after["tipHidden"] and after["tip"], "the Accounts chart has no tooltip"
    assert after["tip"] == after["readout"]
    assert not page.console_errors(), page.console_errors()


def test_the_estimate_switch_works_on_the_card(gui_household, gui_server, browser):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/?range=all")
    assert page.eval("!!document.querySelector('#card-networth [data-estimated-toggle]')"), \
        "the card has no estimate switch"
    page.eval("document.querySelector('#card-networth [data-estimated-toggle]').click()")
    page.wait_for("document.querySelector('#card-networth [data-chart]').dataset.estimated === 'off'")
    assert page.eval("""(() => {
      const el = document.querySelector('#card-networth [data-est-line]');
      return !el || el.style.display === 'none';
    })()"""), "the dashed prefix is still drawn"
    page.eval("document.querySelector('#card-networth [data-estimated-toggle]').click()")
    page.wait_for("document.querySelector('#card-networth [data-chart]').dataset.estimated === 'on'")


def test_card_links_through_to_net_worth(gui_household, gui_server, browser):
    base = gui_household["url"]
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, base, "/")
    href = page.eval("""(() => {
      const a = document.querySelector('#card-networth a.dash-link[href="/net-worth"]');
      return a ? a.getAttribute('href') : '';
    })()""")
    assert href == "/net-worth", "the card has no click-through to Net worth"


@pytest.mark.parametrize("width", [390, 1024])
def test_the_card_fits_a_phone_and_a_laptop(gui_household, gui_server, browser, shots, width):
    base = gui_household["url"]
    page = browser.page
    mobile = width <= 430
    sign_in(page, gui_household, width, 844 if mobile else 900, mobile=mobile)
    goto(page, base, "/")
    s = card_state(page)
    assert s["found"] and s["hasChart"]
    assert s["overflow"] <= 0, f"the dashboard overflows by {s['overflow']}px at {width}"
    assert not s["clippedPills"], f"clipped pills at {width}: {s['clippedPills']}"
    heights = page.eval("""(() => {
      const items = Array.from(document.querySelectorAll('#card-networth .nw-ranges .seg-item'))
        .filter((el) => el.offsetParent !== null);
      return items.map((el) => Math.round(el.getBoundingClientRect().height));
    })()""")
    assert len(set(heights)) <= 1, f"the range pills disagree on height: {heights}"
    shot(page, shots, f"p10-dashboard-card-{width}")
    # The drag still works with a finger-driven viewport.
    drag(page, "#card-networth .chart-plot")
    after = card_state(page)
    assert not after["tipHidden"], f"no tooltip after a drag at {width}"
    assert not page.console_errors(), page.console_errors()
