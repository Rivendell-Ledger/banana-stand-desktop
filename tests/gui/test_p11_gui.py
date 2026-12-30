"""Browser checks for 2.0.4: the dashboard declutter and card resizing, the header's
control row and its unread badge, the cash-flow ribbon, the budget's two tables and the
investments footnote.

Run with:
    BANANA_GUI_SHOTS=/tmp/p11-shots BANANA_GUI_DB=<copy of the live db> \\
    BANANA_GUI_KEY=<fernet key> pytest tests/gui/test_p11_gui.py -q

Assertions are measurements: bounding boxes, scroll widths, grid columns. A screenshot
confirms the look; only the numbers fail a build.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from conftest import sign_in, sqlite


@pytest.fixture(scope="session")
def shots():
    target = os.environ.get("BANANA_GUI_SHOTS")
    if not target:
        return None
    path = Path(target)
    path.mkdir(parents=True, exist_ok=True)
    return path


# The overlap probe: every leaf text block inside a card must sit inside the card's body,
# no two of them may intersect by more than 3px on both axes, and nothing may scroll
# sideways. Line boxes of stacked lines kiss by a pixel or two; a collision is bigger.
MEASURE_CARD = """(() => {
  const box = (el) => { const r = el.getBoundingClientRect();
    return {l: r.left, t: r.top, r: r.right, b: r.bottom}; };
  const out = [];
  document.querySelectorAll('.dash-card').forEach((card) => {
    if (card.hidden) return;
    const body = card.querySelector('.dash-card-body');
    const bb = box(body);
    const blocks = [...body.querySelectorAll('p,li,span,a,b,em,strong,button,h2,h3,td,th,div,small')]
      .filter((el) => !el.closest('[hidden]'))
      .filter((el) => ![...el.children].some((c) => (c.textContent || '').trim()))
      .filter((el) => (el.textContent || '').trim())
      .filter((el) => { const cs = getComputedStyle(el);
        return cs.display !== 'none' && cs.visibility !== 'hidden'; })
      .map((el) => ({text: (el.textContent || '').trim().slice(0, 32), box: box(el)}))
      .filter((b) => b.box.r - b.box.l > 1 && b.box.b - b.box.t > 1);
    blocks.forEach((b) => {
      const o = b.box;
      if (o.l < bb.l - 3 || o.r > bb.r + 3 || o.t < bb.t - 3 || o.b > bb.b + 3)
        out.push({card: card.dataset.card, kind: 'outside', text: b.text});
    });
    for (let i = 0; i < blocks.length; i++) {
      for (let j = i + 1; j < blocks.length; j++) {
        const a = blocks[i].box, c = blocks[j].box;
        const dx = Math.min(a.r, c.r) - Math.max(a.l, c.l);
        const dy = Math.min(a.b, c.b) - Math.max(a.t, c.t);
        if (dx > 3 && dy > 3)
          out.push({card: card.dataset.card, kind: 'overlap',
                    a: blocks[i].text, b: blocks[j].text, dx: +dx.toFixed(1), dy: +dy.toFixed(1)});
      }
    }
    if (body.scrollWidth > body.clientWidth + 1)
      out.push({card: card.dataset.card, kind: 'scroll-x',
                sw: body.scrollWidth, cw: body.clientWidth});
  });
  return out;
})()"""

CARD_GEOMETRY = """(() => {
  const one = (key) => { const c = document.querySelector(`[data-card="${key}"]`);
    const r = c.getBoundingClientRect();
    return {top: Math.round(r.top), left: Math.round(r.left), width: Math.round(r.width),
            size: c.dataset.size}; };
  return {recap: one('recap'), retirement: one('retirement')};
})()"""


def set_size(page, key: str, size: str) -> None:
    page.eval(f"""document.querySelector('[data-card="{key}"] [data-size-set="{size}"]').click()""")
    assert page.wait_for(
        f"""document.querySelector('[data-card="{key}"]').dataset.size === "{size}" """, 5), \
        f"{key} did not take size {size}"


def open_grid(browser, household, width: int, mobile: bool = False):
    page = browser.page
    sign_in(page, household, width=width, height=1000, mobile=mobile)
    page.goto(household["url"] + ("/?customize=1" if width > 719 else "/"))
    page.wait_for("document.querySelector('[data-dash-grid]') !== null")
    if width > 719:
        page.wait_for("document.querySelector('[data-editbar]').hidden === false")
    return page


# ---------------------------------------------------------------- A: declutter + resize
def test_cards_carry_no_subtitle_and_the_recap_row_is_one_row(browser, gui_household, shots):
    page = open_grid(browser, gui_household, 1440)
    assert page.eval("document.querySelectorAll('.dash-card-sub').length") == 0
    geom = page.eval(CARD_GEOMETRY)
    assert geom["recap"]["size"] == "m" and geom["retirement"]["size"] == "s"
    assert geom["recap"]["top"] == geom["retirement"]["top"], geom
    assert geom["recap"]["left"] < geom["retirement"]["left"]
    # They are adjacent in the DOM as well, so the row survives a re-layout.
    order = page.eval("""[...document.querySelectorAll('.dash-card')].map((c) => c.dataset.card)""")
    assert order.index("retirement") == order.index("recap") + 1, order
    assert page.eval("""(() => { const r = document.querySelector('[data-card="recap"]');
        return r.querySelectorAll('.recap-lead .dash-note').length; })()""") == 0
    if shots:
        time.sleep(0.3)
        page.screenshot(shots / "p11-dashboard-1440.png")


@pytest.mark.parametrize("width,mobile", [(1440, False), (1024, False), (390, True)])
def test_every_card_at_every_size_has_no_overlapping_text(browser, gui_household, shots,
                                                          width, mobile):
    page = open_grid(browser, gui_household, width, mobile)
    keys = page.eval("[...document.querySelectorAll('.dash-card')].map((c) => c.dataset.card)")
    assert len(keys) >= 12
    failures = []
    for key in keys:
        for size in ("s", "m", "l"):
            if width > 719:
                set_size(page, key, size)
                time.sleep(0.2)
            else:
                # Under 720px every card is full width and the control is hidden on purpose;
                # write the same state a click would have produced.
                page.eval(f"""(() => {{ const c = document.querySelector('[data-card="{key}"]');
                    c.dataset.size = "{size}";
                    c.className = c.className.replace(/span-[sml]/g, 'span-{size}'); }})()""")
            problems = page.eval(MEASURE_CARD)
            failures.extend([dict(p, card=key, size=size) for p in problems])
    assert failures == [], json.dumps(failures[:6], indent=1)
    if shots and width == 1440:
        page.screenshot(shots / f"p11-sizes-{width}.png")


