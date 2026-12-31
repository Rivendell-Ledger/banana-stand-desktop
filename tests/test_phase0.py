"""Phase 0 acceptance: setup, login, session, CSRF, health, headers."""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app

PASSWORD = "correct horse battery staple"


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "no csrf field in form"
    return match.group(1)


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
        yield c


def create_household(client, email="alex@example.com"):
    page = client.get("/setup")
    assert page.status_code == 200
    token = csrf_of(page.text)
    return client.post(
        "/setup",
        data={
            "csrf": token,
            "household": "The Banana Stand",
            "name": "Alex",
            "email": email,
            "password": PASSWORD,
            "password2": PASSWORD,
        },
        follow_redirects=False,
    )


def sign_in(client, email="alex@example.com", password=PASSWORD):
    page = client.get("/login")
    token = csrf_of(page.text)
    return client.post(
        "/login",
        data={"csrf": token, "email": email, "password": password},
        follow_redirects=False,
    )


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert "version" in body


def test_first_run_redirects_to_setup(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/setup"


def test_setup_rejects_bad_csrf(client):
    client.get("/setup")
    r = client.post(
        "/setup",
        data={"csrf": "wrong", "household": "X", "name": "Z", "email": "z@example.com",
              "password": PASSWORD, "password2": PASSWORD},
        follow_redirects=False,
    )
    assert r.status_code == 400
    assert "Session expired" in r.text


def test_setup_creates_household_and_user(client):
    r = create_household(client)
    assert r.status_code == 303
    assert r.headers["location"] == ("/setup/connect" if config.features()["setup_wizard"] else "/")
    assert db.count("users") == 1
    row = db.query_one("SELECT email, display_name FROM users")
    assert row["email"] == "alex@example.com"
    assert row["display_name"] == "Alex"
    # the door closes behind you
    again = client.get("/setup", follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/login"


def test_login_rejects_wrong_password(client):
    create_household(client)
    r = sign_in(client, password="wrong password entirely")
    assert r.status_code == 401
    assert "incorrect" in r.text.lower()


def test_login_then_home_then_logout(client):
    create_household(client)
    r = sign_in(client)
    assert r.status_code == 303
    # Desktop builds route a fresh household into the guided bank-connect step.
    assert r.headers["location"] == ("/setup/connect" if config.features()["setup_wizard"] else "/")
    assert "bs_session" in r.cookies or "bs_session" in client.cookies

    home = client.get("/")
    assert home.status_code == 200
    assert "Coming up" in home.text
    assert "Alex" in home.text
    assert "% of month" in home.text

    page = client.get("/")
    token = csrf_of(page.text)
    out = client.post("/logout", data={"csrf": token}, follow_redirects=False)
    assert out.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


def test_security_headers(client):
    r = client.get("/healthz")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"


def test_404_page(client):
    r = client.get("/nope")
    assert r.status_code == 404
    assert "huge mistake" in r.text


def test_password_hashing_roundtrip():
    from app.security import hash_password, verify_password

    h = hash_password(PASSWORD)
    assert h.startswith("$argon2id$")
    assert verify_password(h, PASSWORD)
    assert not verify_password(h, PASSWORD + "x")


def test_privacy_mode_is_one_header_toggle_and_survives_reloads(client):
    """Server-rendered from the cookie, so nothing is legible before the blur lands."""
    create_household(client)
    sign_in(client)
    plain = client.get("/")
    assert 'class="is-private"' not in plain.text
    assert plain.text.count("data-privacy") == 1          # the header toggle
    assert 'class="mny"' in plain.text                    # every amount is blur-able

    client.cookies.set("bs_privacy", "1")
    hidden = client.get("/")
    assert 'class="is-private"' in hidden.text
    assert hidden.text.count("data-privacy") == 1


def test_back_to_top_button_is_on_every_page_and_starts_hidden(client):
    """One shell button; JS un-hides it, so it must ship hidden and out of the tab order."""
    create_household(client)
    sign_in(client)
    for path in ("/", "/transactions", "/settings"):
        page = client.get(path)
        assert 'class="top-fab"' in page.text, path
        assert "data-top" in page.text, path
        assert 'aria-label="Back to top"' in page.text, path
        # `hidden` is the initial state: no visible button, nothing to tab into.
        assert '<button class="top-fab" type="button" data-top' in page.text, path
        assert 'data-top aria-label="Back to top" title="Back to top" hidden>' in page.text, path

    # The sign-in screen has no session chrome, but the control is harmless there too.
    client.cookies.clear()
    assert 'class="top-fab"' in client.get("/login").text


def test_back_to_top_circle_is_only_an_arrow(client):
    """No decoration inside the disc: the striped "awning" band read as vertical bars."""
    create_household(client)
    sign_in(client)
    page = client.get("/").text
    assert "top-fab-awning" not in page
    css = client.get("/static/css/app.css").text
    assert ".top-fab-awning" not in css
    # The arrow itself stays.
    assert '<path d="M12 18V6"/>' in page


def test_back_to_top_slot_sits_between_the_nav_and_the_foot(client):
    """On a desktop the circle lives in the sidebar's gap: one button, one slot, in order.

    app.js re-parents the single `.top-fab` node into `[data-top-slot]` at >=1024px and
    puts it back in <body> below that, so the slot must sit between the last primary nav
    item (Retirement) and the foot (Ask Dobby / Settings) in the markup.
    """
    create_household(client)
    sign_in(client)
    page = client.get("/").text
    assert page.count('class="top-fab"') == 1, "one back-to-top button, not two"
    assert page.count("data-top-slot") == 1
    nav = page.index('class="side-nav"')
    slot = page.index("data-top-slot")
    foot = page.index('class="side-foot"')
    assert nav < slot < foot, "the slot must sit between the primary nav and the foot"
    # The slot ships empty — the button is moved in, never duplicated.
    assert '<div class="side-top" data-top-slot></div>' in page
