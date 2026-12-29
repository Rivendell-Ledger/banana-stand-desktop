"""Browser checks for P7b: the Plan screens carry the shell's navigation only.

The old `.subnav` bar (Budget · Bills · Forecast · Goals) was page chrome that repeated
the sidebar; it is gone, so these tests pin the replacement contract:

* every Plan screen has **one** navigation (the shell's), no `.subnav` copy;
* the sidebar / drawer marks the screen you are on (`aria-current="page"`);
* the four screens and their old addresses still resolve;
* the cash forecast, which is not in the sidebar, stays one click from Cash Flow.

Run with:
    BANANA_GUI_DB=<copy of the live db> BANANA_GUI_KEY=<fernet key> \\
    pytest tests/gui/test_p7b_gui.py -q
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


def wait_path(page, expected: str, timeout: float = 8.0) -> str:
    end = time.time() + timeout
    current = ""
    while time.time() < end:
        current = page.eval("location.pathname + (location.search || '')")
        if current == expected:
            return current
        time.sleep(0.1)
    raise AssertionError(f"expected {expected}, still on {current}")


CURRENT = "location.pathname + (location.search || '')"


def goto(page, base: str, path: str, expected: str | None = None) -> str:
    """Navigate and wait for the new document: the driver's goto can return the old one."""
    page.goto(base + path)
    want = expected or path
    end = time.time() + 8
    while time.time() < end:
        if page.eval("document.readyState") == "complete" and page.eval(CURRENT) == want:
            return want
        time.sleep(0.1)
    raise AssertionError(f"{path} did not settle on {want} (on {page.eval(CURRENT)})")


# ---------------------------------------------------------------- one nav, not two
PLAN_SCREENS = [
    ("/budget", "Budget"),
    ("/bills", "Recurring"),
    ("/goals", "Goals"),
    ("/forecast", "Forecasting"),
    ("/bills/new?kind=bill", "Recurring"),
]


def test_plan_screens_carry_the_shell_navigation_only(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    for path, label in PLAN_SCREENS:
        goto(page, gui_household["url"], path, expected=path)
        assert page.eval("document.querySelectorAll('nav.subnav').length") == 0, \
            f"{path} still renders the legacy Plan bar"
        # One sidebar, one phone strip: two landmarks named Primary by design, and no
        # third navigation carrying a copy of the same four links.
        assert page.eval("document.querySelectorAll('nav.side-nav[aria-label=\"Primary\"]').length") == 1
        assert page.eval("document.querySelectorAll('nav[aria-label=\"Plan\"]').length") == 0
        current = page.eval(
            "(() => { const a = document.querySelector('nav.side-nav a[aria-current=\"page\"]');"
            " return a && a.dataset ? a.dataset.nav : ''; })()"
        )
        assert current == label.lower(), f"{path} lights {current!r}, expected {label!r}"
        assert page.eval("document.querySelectorAll('nav').length") <= 4
        shot(page, shots, "p7b-" + path.strip("/").replace("/", "-").replace("?", "-"))


def test_plan_screens_do_not_scroll_sideways_on_a_phone(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 390, 844, mobile=True)
    for path, _label in PLAN_SCREENS[:4]:
        goto(page, gui_household["url"], path, expected=path)
        assert page.eval("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), \
            f"{path} overflows at 390px"
        # The drawer is the navigation at this width; the old bar is not a substitute.
        assert page.eval("document.querySelectorAll('nav.subnav').length") == 0
        assert page.eval("document.querySelector('.tabbar') !== null")


# ---------------------------------------------------------------- old addresses
def test_plan_addresses_still_resolve(browser, gui_household):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, gui_household["url"], "/budget")
    assert "Plan versus actual" in page.eval("document.body.innerText")

    # /budget/plan was the pre-2.0 address for the plan month view.
    page.goto(gui_household["url"] + "/budget/plan")
    assert wait_path(page, "/budget") == "/budget"

    goto(page, gui_household["url"], "/bills")
    assert "Bills & Income" in page.eval("document.body.innerText")
    goto(page, gui_household["url"], "/forecast")
    assert "days" in page.eval("document.body.innerText")
    goto(page, gui_household["url"], "/goals")


def test_the_cash_forecast_is_one_click_from_cash_flow(browser, gui_household, shots):
    page = browser.page
    sign_in(page, gui_household, 1440, 900)
    goto(page, gui_household["url"], "/cash-flow")
    assert page.eval("document.querySelector('.head-actions a[href=\"/forecast\"]') !== null"), \
        "the forecast screen has no entry point now that the Plan bar is gone"
    page.eval("document.querySelector('.head-actions a[href=\"/forecast\"]').click()")
    assert wait_path(page, "/forecast") == "/forecast"
    assert page.eval("document.querySelector('h1') !== null")
    shot(page, shots, "p7b-forecast-from-cash-flow")
