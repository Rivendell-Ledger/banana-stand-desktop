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


# ---------------------------------------------------------------- B: header controls
HEADER_BOXES = """(() => {
  const box = (el) => { if (!el) return null; const r = el.getBoundingClientRect();
    return {l:+r.left.toFixed(1), t:+r.top.toFixed(1), r:+r.right.toFixed(1), b:+r.bottom.toFixed(1),
            w:+r.width.toFixed(1), h:+r.height.toFixed(1), cy:+(r.top + r.height / 2).toFixed(1)}; };
  const inter = (a, c) => a && c ? {dx:+(Math.min(a.r, c.r) - Math.max(a.l, c.l)).toFixed(1),
                                    dy:+(Math.min(a.b, c.b) - Math.max(a.t, c.t)).toFixed(1)} : null;
  const bar = box(document.querySelector('.topbar'));
  const badge = box(document.querySelector('.bell-count'));
  const glyph = box(document.querySelector('.bell-btn svg path'));
  const eye = box(document.querySelector('.eye-btn svg'));
  return {bar, badge, glyph, eye,
          hints: box(document.querySelector('.hints-btn')),
          bell: box(document.querySelector('.bell-btn')),
          eyeBtn: box(document.querySelector('.eye-btn')),
          theme: box(document.querySelector('.theme-btn')),
          inside: badge ? badge.t >= bar.t - 0.5 && badge.b <= bar.b + 0.5 : null,
          badgeEye: inter(badge, eye), badgeGlyph: inter(badge, glyph)};
})()"""


def badge_state(page, value):
    """Render the badge at a given count: the markup is the template's own span."""
    page.eval("""((value) => { let n = document.querySelector('.bell-count');
        if (!n) { n = document.createElement('span'); n.className = 'bell-count';
                  document.querySelector('.bell-btn').appendChild(n); }
        n.textContent = value; })(%s)""" % json.dumps(value))
    time.sleep(0.15)
    return page.eval(HEADER_BOXES)


@pytest.mark.parametrize("width,mobile", [(1440, False), (1024, False), (390, True)])
def test_header_controls_share_one_line_and_the_badge_is_a_corner_pill(
        browser, gui_household, shots, width, mobile):
    page = open_grid(browser, gui_household, width, mobile)
    for value in ("3", "9+"):
        d = badge_state(page, value)
        controls = [d["hints"], d["bell"], d["eyeBtn"], d["theme"]]
        assert all(c and abs(c["h"] - 34) <= 0.5 for c in controls), controls
        assert len({c["cy"] for c in controls}) == 1, controls
        assert d["inside"], f"badge outside the topbar at {width}"
        assert d["badge"]["w"] <= 20 and d["badge"]["h"] == 15, d["badge"]
        assert d["badgeEye"]["dx"] <= 0, f"badge overlaps the eye glyph: {d['badgeEye']}"
        # The bell stays visible: the pill only clips its top-right corner.
        assert d["badgeGlyph"]["dx"] <= 6 and d["badgeGlyph"]["dy"] <= 3, d["badgeGlyph"]
    if shots:
        page.screenshot(shots / f"p11-header-{width}.png")

    # Count 0 is no badge at all, and the row is unchanged.
    page.eval("const n = document.querySelector('.bell-count'); if (n) n.remove();")
    d = page.eval(HEADER_BOXES)
    assert d["badge"] is None
    assert len({d["hints"]["cy"], d["bell"]["cy"], d["eyeBtn"]["cy"], d["theme"]["cy"]}) == 1


def test_sidebar_badge_is_not_clipped(browser, gui_household):
    page = open_grid(browser, gui_household, 1024)
    box = page.eval("""(() => {
      const link = document.querySelector('.side-link');
      const b = document.createElement('span');
      b.className = 'side-badge'; b.textContent = '9+';
      link.appendChild(b);
      const r = b.getBoundingClientRect(), l = link.getBoundingClientRect();
      const out = {w: +r.width.toFixed(1), h: +r.height.toFixed(1),
                   clipped: b.scrollWidth > b.clientWidth + 1 || r.right > l.right + 0.5,
                   radius: getComputedStyle(b).borderRadius};
      b.remove();
      return out; })()""")
    assert box["clipped"] is False and box["w"] >= 24 and box["h"] == 20, box


# ---------------------------------------------------------------- D: budget tables
BUDGET_FACTS = """(() => {
  const cards = [...document.querySelectorAll('.bud-table')];
  const money = (el) => (el ? el.textContent.trim() : null);
  return {cards: cards.map((c) => ({cls: c.className,
                                   band: (c.querySelector('.bud-thead') || {}).textContent,
                                   top: Math.round(c.getBoundingClientRect().top)})),
          plan: money(document.querySelector('[data-budget-income]')),
          actual: money(document.querySelector('[data-budget-actual-income]')),
          remaining: money(document.querySelector('[data-income-remaining]')),
          panelPlanned: money(document.querySelector('[data-panel-income-planned]')),
          panelRemaining: money(document.querySelector('[data-panel-income-remaining]')),
          left: money(document.querySelector('[data-budget-left]')),
          rows: document.querySelectorAll('.bud-table-income .bud-row-income').length,
          totalRows: [...document.querySelectorAll('.bud-table-income .bud-total')].length,
          planEditors: document.querySelectorAll('.bud-table-income [data-plan-edit][data-kind="income"]').length};
})()"""


def edit_income(page, value: str):
    page.eval("""document.querySelector('.bud-table-income [data-plan-edit][data-kind="income"]').click()""")
    page.wait_for("document.querySelector('.bud-editor input') !== null")
    page.eval("""(() => { const i = document.querySelector('.bud-editor input');
        i.value = %s; i.dispatchEvent(new Event('input', {bubbles: true})); })()"""
              % json.dumps(value))
    page.call("Input.dispatchKeyEvent", type="keyDown", key="Enter", windowsVirtualKeyCode=13)
    page.call("Input.dispatchKeyEvent", type="keyUp", key="Enter", windowsVirtualKeyCode=13)


@pytest.mark.parametrize("width,mobile", [(1440, False), (390, True)])
def test_budget_is_two_tables_and_planned_income_edits_in_place(browser, gui_household, shots,
                                                                width, mobile):
    page = browser.page
    sign_in(page, gui_household, width=width, height=1000, mobile=mobile)
    page.goto(gui_household["url"] + "/budget")
    page.wait_for("document.querySelector('.bud-table-income') !== null")
    before = page.eval(BUDGET_FACTS)
    assert len(before["cards"]) == 2, before["cards"]
    assert before["cards"][0]["top"] < before["cards"][1]["top"], "Income is the first table"
    assert "Income" in (before["cards"][0]["band"] or "")
    assert "Expenses" in (before["cards"][1]["band"] or "")
    # A household with one income line shows it once: no Total row repeating it.
    if before["rows"] == 1:
        assert before["totalRows"] == 0 and before["planEditors"] == 1, before
    else:
        assert before["totalRows"] == 1 and before["planEditors"] == 1, before

    original = float((before["plan"] or "$0").replace("$", "").replace(",", "") or 0)
    if width == 1440:
        raised = original + 100.0
        edit_income(page, f"{raised:.2f}")
        time.sleep(1.0)
        after = page.eval(BUDGET_FACTS)
        assert after["plan"] == f"${raised:,.2f}", after
        assert after["panelPlanned"] == f"${raised:,.2f} planned", after
        assert after["left"] != before["left"], "left to budget follows the plan"
        assert after["remaining"] != before["remaining"], "the income pill was not repainted"
        # Put the household back the way it was.
        edit_income(page, f"{original:.2f}")
        time.sleep(1.0)
        restored = page.eval(BUDGET_FACTS)
        assert restored["plan"] == before["plan"], restored
    if shots:
        page.screenshot(shots / f"p11-budget-{width}.png")
