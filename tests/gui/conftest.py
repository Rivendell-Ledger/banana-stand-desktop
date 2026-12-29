"""Fixtures for the browser tests: a throwaway server, a real Chromium, a test session.

The server always runs against a COPY of whatever database is handed to it
(`BANANA_GUI_DB`), never the live service, on a spare port, with its own data, backup,
log and secret directories. With no database handed in it starts empty and signs a
household up through the real setup form.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import secrets as pysecrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

# pytest prepends this directory when it imports the module, but be explicit: the driver
# is a sibling file, not an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp import Browser, Page, chrome_path, free_port  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
PASSWORD = "correct horse battery staple"


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(scope="session")
def gui_server(tmp_path_factory):
    if not chrome_path():
        pytest.skip("no Chromium binary for the GUI tests")
    base = tmp_path_factory.mktemp("gui")
    data = base / "data"
    data.mkdir()
    secret = base / "secret"
    secret.mkdir()
    dbfile = data / "gui.db"
    source = os.environ.get("BANANA_GUI_DB")
    if source and Path(source).exists():
        shutil.copy2(source, dbfile)
    key = os.environ.get("BANANA_GUI_KEY")
    if key and Path(key).exists():
        shutil.copy2(key, secret / "fernet.key")
        os.chmod(secret / "fernet.key", 0o600)

    env = dict(os.environ)
    env.update(
        BANANA_DATA=str(data), BANANA_DB=str(dbfile), BANANA_BACKUPS=str(base / "backups"),
        BANANA_LOGS=str(base / "logs"), BANANA_SECRETS=str(secret), BANANA_ENV="dev",
        BANANA_EDITION=os.environ.get("BANANA_EDITION", "desktop"),
        BANANA_EXTENSIONS=os.environ.get("BANANA_EXTENSIONS", ""),
        BANANA_DEBUG_UI="1",   # the styleguide is a test surface, not a shipped page
        BANANA_EXT_DIR=os.environ.get("BANANA_EXT_DIR", str(REPO / "app" / "ext")),
        PYTHONUNBUFFERED="1",
    )
    port = free_port(9500)
    log = open(base / "server.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 40
    ready = False
    while time.time() < deadline:
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    if not ready:
        proc.terminate()
        pytest.fail(f"the throwaway server did not start; log: {(base / 'server.log').read_text()[-2000:]}")
    try:
        yield {"url": url, "db": dbfile, "base": base, "data": data}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def sqlite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture(scope="session")
def gui_household(gui_server):
    """A signed-in owner plus a little deterministic data (no personal rows)."""
    url = gui_server["url"]
    db = gui_server["db"]
    with sqlite(db) as conn:
        has_user = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
    if not has_user:
        with httpx.Client(base_url=url, follow_redirects=False) as client:
            page = client.get("/setup")
            import re
            token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            client.post("/setup", data={
                "csrf": token, "household": "GUI Household", "name": "GUI Tester",
                "email": "gui@example.test", "password": PASSWORD, "password2": PASSWORD,
                "hint": "",
            })
    with sqlite(db) as conn:
        now = datetime.now(timezone.utc)
        hid = conn.execute("SELECT id FROM households ORDER BY id LIMIT 1").fetchone()[0]
        uid = conn.execute("SELECT id FROM users WHERE household_id = ? ORDER BY id LIMIT 1",
                           (hid,)).fetchone()[0]
        account = conn.execute(
            "SELECT id FROM accounts WHERE household_id = ? ORDER BY id LIMIT 1", (hid,)).fetchone()
        if account is None:
            cur = conn.execute(
                "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
                " institution, mask, created_at, updated_at) VALUES (?,?,?,?,1,?,?,?,?)",
                (hid, "GUI Checking", "checking", 250000, "Test Bank", "0001",
                 now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")))
            account_id = cur.lastrowid
        else:
            account_id = account[0]
        marker = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE household_id = ? AND merchant LIKE 'GUI %'",
            (hid,)).fetchone()[0]
        if not marker:
            today = now.date()
            rows = [
                (account_id, -1250, "GUI Coffee Roasters", today.isoformat()),
                (account_id, -8950, "GUI Grocery Market", (today - timedelta(days=1)).isoformat()),
                (account_id, 250000, "GUI Payroll", (today - timedelta(days=3)).isoformat()),
            ]
            for acct, cents, merchant, day in rows:
                conn.execute(
                    "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,"
                    " amount_cents, merchant, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (hid, acct, day, day, cents, merchant,
                     now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds")))
        conn.commit()
        # A session for the browser. Minted on the COPY, deleted with the temp dir.
        token = pysecrets.token_urlsafe(48)
        conn.execute(
            "INSERT INTO sessions(id, user_id, token_hash, created_at, last_seen_at, expires_at)"
            " VALUES (?,?,?,?,?,?)",
            (pysecrets.token_hex(16), uid, hashlib.sha256(token.encode()).hexdigest(),
             _iso(now), _iso(now), _iso(now + timedelta(days=2))))
        conn.commit()
    return {"url": url, "db": db, "token": token, "household_id": hid, "user_id": uid,
            "account_id": account_id, "base": gui_server["base"]}


@pytest.fixture(autouse=True)
def clean_prefs(gui_household):
    """Each test starts from the schema defaults, so order cannot leak a theme."""
    with sqlite(gui_household["db"]) as conn:
        conn.execute("DELETE FROM user_prefs WHERE user_id = ?", (gui_household["user_id"],))
        conn.commit()
    yield


@pytest.fixture(scope="session")
def browser(gui_household):
    port = free_port(9700)
    profile = gui_household["base"] / "chrome-profile"
    with Browser(port, profile) as instance:
        yield instance


def set_host(page: Page, url: str) -> str:
    """Point the page at the app and make sure the origin is the one we test on."""
    page.goto(url)
    return page.eval("location.origin")


def sign_in(page: Page, household: dict, width: int = 1440, height: int = 900,
            mobile: bool = False) -> None:
    """Emulate first, then set the cookie — changing emulation drops cookies."""
    page.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
              deviceScaleFactor=1, mobile=mobile)
    page.call("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5)
    page.call("Network.enable")
    page.call("Network.setCookie", name="bs_session", value=household["token"],
              url=household["url"] + "/", path="/", httpOnly=True)
    # A privacy cookie from an earlier test would outrank the (reset) database row.
    page.call("Network.deleteCookies", name="bs_privacy", url=household["url"] + "/")
    page.goto(household["url"] + "/")
    assert page.eval("document.querySelector('.brand, .side-brand') !== null"), "not signed in"
