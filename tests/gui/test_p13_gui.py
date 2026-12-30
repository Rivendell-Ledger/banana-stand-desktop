"""Browser checks for 2.0.6: the back-to-top circle lives in the desktop sidebar.

On a desktop (>=1024px, sidebar visible) the single `.top-fab` button is re-parented into
the sidebar's gap between the last primary nav item (Retirement) and the foot (Ask Dobby /
Settings), centred in that gap. Below 1024px the sidebar is a drawer, so the same button
floats in the corner as before. The assertions are measurements: bounding boxes, centres,
hit-tests — a screenshot only confirms the look.

Run with:
    BANANA_GUI_SHOTS=/tmp/p13-shots BANANA_GUI_DB=<copy of the live db> \\
    BANANA_GUI_KEY=<fernet key> pytest tests/gui/test_p13_gui.py -q
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from conftest import sign_in


@pytest.fixture(scope="session")
def shots():
    target = os.environ.get("BANANA_GUI_SHOTS")
    if not target:
        return None
    path = Path(target)
    path.mkdir(parents=True, exist_ok=True)
    return path


# Every number the change is judged on, in one pass: the button, the last nav item, the
# foot and its Settings link, the sidebar itself, plus the hit-test at the button's centre.
BOXES = """(() => {
  const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect();
    return {l:+r.left.toFixed(1), t:+r.top.toFixed(1), r:+r.right.toFixed(1), b:+r.bottom.toFixed(1),
            w:+r.width.toFixed(1), h:+r.height.toFixed(1), cx:+(r.left+r.width/2).toFixed(1),
            cy:+(r.top+r.height/2).toFixed(1)}; };
  const fab = document.querySelector('[data-top]');
  const links = [...document.querySelectorAll('.side-nav .side-link')];
  const last = links[links.length - 1];
  const foot = document.querySelector('.side-foot');
  const settings = [...document.querySelectorAll('.side-foot a.side-link')].pop();
  const side = document.querySelector('.sidebar');
  const f = box(fab), l = box(last), s = box(settings), ft = box(foot), sd = box(side);
  return {fab: f, last: l, settings: s, foot: ft, side: sd,
          lastLabel: last ? last.textContent.trim() : null,
          parent: fab.parentElement.className, parentTag: fab.parentElement.tagName, inSidebar: !!fab.closest('.sidebar'),
          position: getComputedStyle(fab).position,
          hidden: fab.hidden, shown: fab.dataset.shown || null,
          count: document.querySelectorAll('[data-top]').length,
          gapCenter: l && ft ? +((l.b + ft.t) / 2).toFixed(1) : null,
          sideCenter: sd ? +((sd.l + sd.r) / 2).toFixed(1) : null,
          hit: f && f.w ? (() => { const el = document.elementFromPoint(f.cx, f.cy);
            return el && el.closest('[data-top]') ? 'top-fab' : (el ? el.tagName : null); })() : null,
          scrollY: Math.round(window.scrollY), vw: innerWidth, vh: innerHeight,
          overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth};
})()"""


def open_page(browser, household, width: int, mobile: bool = False, theme: str = "dark"):
    page = browser.page
    sign_in(page, household, width=width, height=900, mobile=mobile)
    page.eval(f"document.documentElement.dataset.theme = '{theme}'")
    return page


def scroll_down(page, y: int = 1600) -> None:
    page.eval(f"window.scrollTo(0, {y})")
    assert page.wait_for("document.querySelector('[data-top]').dataset.shown === '1'", 5), \
        "the circle never appeared after scrolling"


def collapse(page) -> None:
    """The rail state the server renders from prefs.sidebar_collapsed — same class."""
    page.eval("document.body.classList.add('is-nav-collapsed')")
    time.sleep(0.2)


# ---------------------------------------------------------------- desktop: in the gap
@pytest.mark.parametrize("width", [1440, 1024])
@pytest.mark.parametrize("collapsed", [False, True])
@pytest.mark.parametrize("theme", ["dark", "light"])
def test_circle_sits_in_the_sidebar_gap(browser, gui_household, shots, width, collapsed, theme):
    page = open_page(browser, gui_household, width, theme=theme)
    if collapsed:
        collapse(page)

    # Before any scrolling: one button, hidden, already in the sidebar's slot.
    before = page.eval(BOXES)
    assert before["count"] == 1, "the control must exist once"
    assert before["hidden"] is True and before["shown"] is None, before
    assert before["inSidebar"] is True and before["parent"] == "side-top", before
    assert before["lastLabel"] == "Retirement", before["lastLabel"]

    scroll_down(page)
    time.sleep(0.25)
    d = page.eval(BOXES)
    f, l, s, ft, sd = d["fab"], d["last"], d["settings"], d["foot"], d["side"]
    assert d["count"] == 1, "re-parenting must not duplicate the button"
    assert d["hidden"] is False and d["shown"] == "1", d
    assert d["position"] == "absolute", d["position"]

    # The same circle, inside the sidebar, on the gap's centre line.
    assert (f["w"], f["h"]) == (46, 46), f
    assert d["inSidebar"] and f["l"] >= sd["l"] and f["r"] <= sd["r"], (f, sd)
    assert abs(f["cx"] - d["sideCenter"]) <= 1, (f["cx"], d["sideCenter"])
    assert abs(f["cy"] - d["gapCenter"]) <= 1, (f["cy"], d["gapCenter"])

    # Below Retirement, above the foot and above Settings — never on either.
    assert f["t"] >= l["b"], (f, l)
    assert f["b"] <= ft["t"], (f, ft)
    assert f["b"] <= s["t"], (f, s)

    assert d["hit"] == "top-fab", d["hit"]
    assert d["overflowX"] == 0, d["overflowX"]
    if shots:
        state = "collapsed" if collapsed else "expanded"
        page.screenshot(shots / f"p13-sidebar-{width}-{state}-{theme}.png")


def test_the_real_collapse_toggle_keeps_the_circle_in_the_rail(browser, gui_household):
    """The header's toggle, not a hand-set class: the rail is 76px and the circle fits."""
    page = open_page(browser, gui_household, 1024)
    page.eval("document.querySelector('[data-sidebar-toggle]').click()")
    assert page.wait_for("document.body.classList.contains('is-nav-collapsed')", 5)
    scroll_down(page)
    time.sleep(0.3)
    d = page.eval(BOXES)
    f, sd = d["fab"], d["side"]
    assert sd["w"] == 76, sd
    assert f["l"] >= sd["l"] and f["r"] <= sd["r"], (f, sd)
    assert abs(f["cx"] - d["sideCenter"]) <= 1, (f["cx"], d["sideCenter"])
    assert abs(f["cy"] - d["gapCenter"]) <= 1, (f["cy"], d["gapCenter"])
    assert d["hit"] == "top-fab"
    # Put the preference back the way it was found.
    page.eval("document.querySelector('[data-sidebar-toggle]').click()")
    assert page.wait_for("!document.body.classList.contains('is-nav-collapsed')", 5)


# ---------------------------------------------------------------- phone: unchanged
def test_phone_keeps_the_floating_circle(browser, gui_household, shots):
    page = open_page(browser, gui_household, 390, mobile=True)
    before = page.eval(BOXES)
    assert before["count"] == 1 and before["hidden"] is True
    assert before["inSidebar"] is False and before["parentTag"] == "BODY", before

    scroll_down(page)
    time.sleep(0.25)
    d = page.eval(BOXES)
    f = d["fab"]
    assert d["position"] == "fixed" and d["inSidebar"] is False, d
    assert (f["w"], f["h"]) == (42, 42), f
    assert f["l"] == 12, f
    assert abs(f["b"] - (d["vh"] - 12)) <= 1, (f, d["vh"])
    assert d["hit"] == "top-fab", d["hit"]
    assert d["overflowX"] == 0
    if shots:
        page.screenshot(shots / "p13-phone-390.png")


# ---------------------------------------------------------------- it still works
@pytest.mark.parametrize("width,mobile", [(1440, False), (390, True)])
def test_clicking_the_circle_returns_to_the_top(browser, gui_household, width, mobile):
    page = open_page(browser, gui_household, width, mobile=mobile)
    scroll_down(page)
    time.sleep(0.25)
    d = page.eval(BOXES)
    assert d["hit"] == "top-fab", d["hit"]
    x, y = d["fab"]["cx"], d["fab"]["cy"]
    page.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
    page.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
    assert page.wait_for("window.scrollY === 0", 6), f"still at {page.eval('window.scrollY')}"
    # Keyboard users land on the page, not on the button.
    assert page.eval("document.activeElement.tagName") == "MAIN"
