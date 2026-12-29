"""P7a: the 2.0 release note — page, About link, and the bell's one-time notice."""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import alerts, config, db
from app.main import app

PASSWORD = "correct horse battery staple"


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture(autouse=True)
def clean_db():
    db.reset_connections()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    db.migrate()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        page = c.get("/setup")
        c.post("/setup", data={"csrf": csrf_of(page.text), "household": "Notes",
                               "name": "Notes", "email": "notes@example.com",
                               "password": PASSWORD, "password2": PASSWORD, "hint": ""},
               follow_redirects=False)
        page = c.get("/login")
        c.post("/login", data={"csrf": csrf_of(page.text), "email": "notes@example.com",
                               "password": PASSWORD}, follow_redirects=False)
        yield c


def test_page_renders_plain_language_and_no_personal_data(client):
    page = client.get("/whats-new")
    assert page.status_code == 200
    body = page.text
    assert "What's new in the Stand 2.0" in body
    for topic in ("Dashboard", "Transactions", "Cash Flow", "Reports", "Budget",
                  "Recurring", "Goals", "Investments", "Forecasting", "Privacy mode"):
        assert topic in body, topic
    assert "Notes Household" not in body          # no household name in a release note
    assert re.search(r"\$[\d,]+\.\d\d", body) is None, "a real balance leaked into the notes"


def test_about_links_to_the_release_note(client):
    page = client.get("/settings/about")
    assert page.status_code == 200
    assert 'href="/whats-new"' in page.text


def test_bell_shows_the_note_once(client):
    hid = db.query_one("SELECT id FROM households")["id"]
    items = alerts.evaluate(hid)
    assert any(item["kind"] == "whats_new" for item in items)
    first = client.get("/").text
    assert "/whats-new" in first

    # Opening the page is the receipt: the note is gone on the next render.
    assert client.get("/whats-new").status_code == 200
    assert db.query_one("SELECT value_json FROM settings WHERE household_id = ? AND key = ?",
                        (hid, "whats_new_seen"))["value_json"] == f'"{config.WHATS_NEW_KEY}"'
    items = alerts.evaluate(hid)
    assert not any(item["kind"] == "whats_new" for item in items)
    assert "/whats-new" not in client.get("/").text.split("bell-panel")[0]


def test_release_note_is_not_reannounced_by_a_fix_version(client):
    """A 2.0.1 build keeps the same key, so the note does not come back."""
    hid = db.query_one("SELECT id FROM households")["id"]
    client.get("/whats-new")
    assert config.WHATS_NEW_KEY == "2.0"
    assert not any(i["kind"] == "whats_new" for i in alerts.evaluate(hid))
