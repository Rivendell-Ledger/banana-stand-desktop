"""Browser checks for P6: the Import-from-Monarch wizard.

Run with:
    BANANA_GUI_SHOTS=/root/banana-stand-review/gui-qa/p6 pytest tests/gui/test_p6_gui.py -q

The database is a throwaway copy and the CSV is generated here (`GUI Monarch …` rows), so
a screenshot can never contain the household's real export. Assertions are outcomes: the
step that renders, the row the apply wrote, the row the undo removed.
"""
from __future__ import annotations

import csv
import io
import json
import os
import time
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

HEADER = ["Date", "Merchant", "Category", "Account", "Original Statement", "Notes", "Amount",
          "Tags", "Owner", "Reviewed", "Reviewed At", "Reviewed By", "Pending", "Id"]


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


def ev(selector: str) -> str:
    """A CSS selector as a JS string literal — quotes inside selectors break f-strings."""
    return json.dumps(selector)


def click(page, selector: str) -> None:
    page.eval(f"(() => {{ const el = document.querySelector({ev(selector)});"
              " if (!el) throw new Error('missing element'); el.click(); })()")


def submit_form(page, selector: str) -> None:
    page.eval(f"document.querySelector({ev(selector)}).requestSubmit()")


def monarch_csv(path: Path) -> Path:
    rows = [
        ["2023-04-03", "GUI Monarch Grocer", "Groceries", "GUI Checking (...0001)",
         "GUI MONARCH GROCER", "", "-42.10", "", "Shared", "Reviewed", "2023-04-04", "",
         "false", "gui-1"],
        ["2023-04-04", "GUI Monarch Payroll", "Paychecks", "GUI Checking (...0001)",
         "GUI PAYROLL", "", "2500.00", "", "Shared", "Reviewed", "2023-04-04", "",
         "false", "gui-2"],
        ["2023-04-05", "GUI Monarch Transfer", "Transfer", "GUI Checking (...0001)",
         "", "", "-700.00", "", "Shared", "", "", "", "false", "gui-3"],
        ["2023-04-06", "GUI Monarch Legacy", "Groceries", "GUI Closed MMA (...9999)",
         "", "", "-9.99", "", "Shared", "", "", "", "false", "gui-4"],
    ]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(HEADER)
    for row in rows:
        writer.writerow(row)
    path.write_text(buf.getvalue(), encoding="utf-8")
    return path


def upload(page, csv_path: Path, form_selector: str = "form[action$='/upload']") -> None:
    page.eval(f"document.querySelector({ev(form_selector)}).scrollIntoView()")
    doc = page.call("DOM.getDocument")
    node = page.call("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector="#mi-file")
    page.call("DOM.setFileInputFiles", files=[str(csv_path)], nodeId=node["nodeId"])
    submit_form(page, form_selector)
    assert page.wait_for("document.querySelector('.mi-steps') !== null", timeout=12), \
        "the wizard did not render the next step"
    page.wait_for("document.readyState === 'complete'")


def submit(page, selector: str = "form.mi-form") -> None:
    submit_form(page, selector)
    page.wait_for("document.readyState === 'complete'", timeout=12)
    time.sleep(0.2)


def test_wizard_walks_every_step_applies_and_undoes(browser, gui_household, shots, tmp_path):
    page = browser.page
    sign_in(page, gui_household)
    base = gui_household["url"]

    page.goto(base + "/settings/data")
    assert "Import from Monarch" in page.eval("document.body.innerText")
    assert console_problems(page) == []
    shot(page, shots, "01-settings-data-1440-dark")

    page.goto(base + "/settings/data/import/monarch")
    assert "the two monarch files" in page.eval("document.body.innerText").lower()
    shot(page, shots, "02-step1-upload-1440-dark")

    csv_path = monarch_csv(tmp_path / "GUI-Monarch.csv")
    upload(page, csv_path)
    body = page.eval("document.body.innerText").lower()
    assert "where each account's rows land" in body, body[:400]
    assert page.eval("document.querySelectorAll('table.mi-table tbody tr').length") == 2
    shot(page, shots, "03-step2-accounts-1440-dark")

    # choose "history-only" for the closed account, exactly as a person would
    page.eval("""(() => {
        const sel = document.querySelector('select[name="acct_1"]');
        sel.value = 'create';
        sel.dispatchEvent(new Event('change', {bubbles: true}));
    })()""")
    submit_form(page, 'form[action$="/accounts"]')
    page.wait_for("document.querySelector('select[name^=cat_]') !== null", timeout=12)
    body = page.eval("document.body.innerText").lower()
    assert "monarch categories" in body
    shot(page, shots, "04-step3-categories-1440-dark")

    # back, then forward again: the mapping survives the round trip
    click(page, "button[formaction$='/back'][value='accounts']")
    page.wait_for("document.querySelector('select[name=\"acct_1\"]') !== null", timeout=12)
    assert page.eval("document.querySelector('select[name=\"acct_1\"]').value") == "create"
    submit_form(page, 'form[action$="/accounts"]')
    page.wait_for("document.querySelector('select[name^=cat_]') !== null", timeout=12)
    assert console_problems(page) == []

    submit_form(page, 'form[action$="/categories"]')
    page.wait_for("document.querySelector('.mi-apply') !== null", timeout=15)
    body = page.eval("document.body.innerText").lower()
    assert "nothing written yet" in body
    assert "to import" in body
    preview = page.eval("document.querySelector('.mi-tile.is-accent .mi-tile-value').innerText")
    assert preview.strip() == "4"
    shot(page, shots, "05-step4-preview-1440-dark")

    submit_form(page, 'form[action$="/apply"]')
    assert page.wait_for("location.pathname === '/settings/data/import/history'", timeout=20)
    page.wait_for("document.querySelector('[data-import-result]') !== null", timeout=10)
    body = page.eval("document.body.innerText").lower()
    assert "rows added" in body and "reconciliation" in body
    shot(page, shots, "06-result-1440-dark")

    with sqlite(gui_household["db"]) as conn:
        # Count this run's batch, not every batch in the database: the fixture may be a
        # copy of a household that has imported before.
        batch_id = conn.execute("SELECT MAX(id) FROM import_batches").fetchone()[0]
        imported = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE household_id = ? AND import_batch_id = ?",
            (gui_household["household_id"], batch_id)).fetchone()[0]
        transfer = conn.execute(
            "SELECT is_transfer FROM transactions WHERE household_id = ? AND merchant ="
            " 'GUI Monarch Transfer'", (gui_household["household_id"],)).fetchone()
        hist = conn.execute("SELECT history_only, archived_at FROM accounts WHERE name ="
                            " 'GUI Closed MMA'").fetchone()
        batch = conn.execute("SELECT id, kind, imported_count FROM import_batches"
                             " ORDER BY id DESC LIMIT 1").fetchone()
    assert imported == 4
    assert transfer[0] == 1
    assert hist is not None and hist[0] == 1 and hist[1]
    assert batch["kind"] == "monarch" and batch["imported_count"] == 4
    assert console_problems(page) == []

    # undo from the history table's row button (the renderer has no dialog handler)
    page.eval("""(() => {
        const b = document.querySelector('[data-import-result] button[data-confirm]')
               || document.querySelector('table.mi-table button[data-confirm]');
        b.removeAttribute('data-confirm');
        b.click();
    })()""")
    page.wait_for("document.body.innerText.includes('rows removed')", timeout=15)
    with sqlite(gui_household["db"]) as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE household_id = ? AND import_batch_id = ?",
            (gui_household["household_id"], batch["id"])).fetchone()[0]
        undone = conn.execute("SELECT undone_at FROM import_batches WHERE id = ?",
                              (batch["id"],)).fetchone()[0]
    assert left == 0 and undone
    shot(page, shots, "07-undone-1440-dark")
    assert console_problems(page) == []


def test_wizard_steps_at_every_width_in_both_themes(browser, gui_household, shots, tmp_path):
    page = browser.page
    csv_path = monarch_csv(tmp_path / "GUI-Monarch.csv")
    base = gui_household["url"]
    for theme in ("dark", "light"):
        for width, label in ((1440, "1440"), (1024, "1024"), (390, "390")):
            sign_in(page, gui_household, width=width, height=900, mobile=width < 600)
            if theme == "light":
                page.eval("(() => { if (document.documentElement.dataset.theme !== 'light')"
                          " { document.querySelector('[data-theme-toggle]').click(); } })()")
                assert page.wait_for("document.documentElement.dataset.theme === 'light'")
            page.goto(base + "/settings/data/import/monarch")
            upload(page, csv_path)
            submit_form(page, 'form[action$="/accounts"]')
            page.wait_for("document.querySelector('select[name^=cat_]') !== null", timeout=12)
            submit_form(page, 'form[action$="/categories"]')
            page.wait_for("document.querySelector('.mi-apply') !== null", timeout=15)
            assert page.eval("document.documentElement.scrollWidth ==="
                             " document.documentElement.clientWidth"), (width, theme)
            assert console_problems(page) == [], (width, theme)
            shot(page, shots, f"08-preview-{label}-{theme}")
            if theme == "light":
                page.eval("(() => { document.querySelector('[data-theme-toggle]').click(); })()")
                page.wait_for("document.documentElement.dataset.theme !== 'light'")