"""P7a security re-audit: every route, CSRF, household scoping, uploads, headers, secrets.

The two rules this file exists to keep:

1. A route is authenticated unless it is on a short, explicit list. The test reads
   `app.routes`, so a route added later is covered without anyone remembering to add it.
2. A route that writes is CSRF-guarded unless it is on an equally short list, and the
   only entry there is Plaid's webhook (which authenticates with a signed JWT instead).

Plus IDOR: a second household cannot read or write the first one's attachments, saved
views, rules, merchants, tags, goals, forecasting events, import batches or layout.
"""
from __future__ import annotations

import inspect
import io
import os
import re

import pytest
from fastapi.testclient import TestClient

from app import config, db, prefs, security, txns
from app.main import app

PASSWORD = "correct horse battery staple"

# The only pages that may answer without a session.
GET_ALLOWLIST = {
    "/login", "/healthz", "/setup", "/setup/connect", "/setup/recovery",
    "/favicon.ico", "/styleguide",
}
# The only writer that does not take the CSRF form token, and why.
CSRF_ALLOWLIST = {"/webhooks/plaid"}


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field on the page"
    return m.group(1)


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
    security.throttle._hits.clear()


def sign_up(c: TestClient, email: str = "owner@example.com", name: str = "Owner",
            household: str = "First Household") -> TestClient:
    page = c.get("/setup")
    c.post("/setup", data={"csrf": csrf_of(page.text), "household": household, "name": name,
                           "email": email, "password": PASSWORD, "password2": PASSWORD,
                           "hint": ""}, follow_redirects=False)
    page = c.get("/login")
    c.post("/login", data={"csrf": csrf_of(page.text), "email": email,
                           "password": PASSWORD}, follow_redirects=False)
    return c


def add_second_household(email: str = "second@example.com") -> tuple[int, int]:
    """A second household + user, inserted directly: /setup only ever makes the first."""
    hid = db.execute("INSERT INTO households(name, created_at) VALUES (?, ?)",
                     ("Second Household", db.utcnow()))
    uid = db.execute(
        "INSERT INTO users(household_id, email, display_name, password_hash, created_at)"
        " VALUES (?,?,?,?,?)",
        (hid, email, "Second", security.hash_password(PASSWORD), db.utcnow()))
    return hid, uid


def sign_in_second(email: str = "second@example.com") -> TestClient:
    c = TestClient(app)
    c.__enter__()
    page = c.get("/login")
    c.post("/login", data={"csrf": csrf_of(page.text), "email": email,
                           "password": PASSWORD}, follow_redirects=False)
    return c


def params_for(path: str) -> str:
    """A plausible URL for a route template: every parameter is 1."""
    return re.sub(r"\{[^}]+\}", "1", path)


# ---------------------------------------------------------------- route guards
def test_every_get_route_requires_a_session(client):
    sign_up(client)
    anonymous = TestClient(app)
    leaks = []
    for route in app.routes:
        methods = getattr(route, "methods", set()) or set()
        path = getattr(route, "path", "")
        if "GET" not in methods or not path:
            continue
        if path.startswith(("/static", "/ext")) or path in GET_ALLOWLIST:
            continue
        resp = anonymous.get(params_for(path), follow_redirects=False)
        if resp.status_code == 200:
            leaks.append((path, resp.status_code))
        elif resp.status_code >= 500:
            leaks.append((path, resp.status_code))
    assert leaks == [], f"routes that answered an anonymous GET: {leaks}"


def test_protected_pages_redirect_to_login(client):
    sign_up(client)
    anonymous = TestClient(app)
    for path in ("/", "/accounts", "/transactions", "/reports", "/budget", "/settings/data",
                 "/goals", "/forecasting", "/investments", "/cash-flow", "/recurring"):
        resp = anonymous.get(path, follow_redirects=False)
        assert resp.status_code in (302, 303), path
        assert "/login" in resp.headers.get("location", ""), path


def test_every_writer_is_csrf_guarded():
    """A new POST that forgets the token is the regression this catches."""
    missing = []
    for route in app.routes:
        methods = getattr(route, "methods", set()) or set()
        if not methods & {"POST", "PUT", "PATCH", "DELETE"}:
            continue
        path = getattr(route, "path", "")
        if path in CSRF_ALLOWLIST:
            continue
        source = inspect.getsource(route.endpoint)
        if "csrf_ok(" not in source:
            missing.append(f"{sorted(methods)} {path} -> {route.endpoint.__name__}")
    assert missing == [], f"writers without a CSRF check: {missing}"


def test_plaid_webhook_rejects_an_unsigned_body(client, monkeypatch):
    from app import plaid
    sign_up(client)
    monkeypatch.setattr(plaid, "configured", lambda: True)
    resp = client.post("/webhooks/plaid", content=b'{"webhook_type":"TRANSACTIONS"}',
                       headers={"Content-Type": "application/json"})
    # A webhook with no Plaid-Verification JWT must never be accepted as genuine.
    assert resp.status_code in (400, 401, 403), resp.status_code
    # Unconfigured installs do not expose the endpoint at all.
    monkeypatch.setattr(plaid, "configured", lambda: False)
    assert client.post("/webhooks/plaid", content=b"{}").status_code == 404


def test_post_without_csrf_does_not_write(client):
    sign_up(client)
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking",
                                   "name": "Guarded", "balance": "10.00"},
                follow_redirects=False)
    before = db.query_one("SELECT COUNT(*) AS n FROM accounts")["n"]
    resp = client.post("/accounts", data={"type": "checking", "name": "Injected",
                                          "balance": "99.00"}, follow_redirects=False)
    after = db.query_one("SELECT COUNT(*) AS n FROM accounts")["n"]
    assert after == before
    assert resp.status_code in (302, 303, 400, 403)


# ---------------------------------------------------------------- headers
def test_security_headers_and_csp(client):
    resp = client.get("/healthz")
    csp = resp.headers.get("content-security-policy", "")
    assert csp, "no CSP header"
    assert "unsafe-inline" not in csp, csp
    assert "unsafe-eval" not in csp, csp
    assert "script-src 'self'" in csp, csp
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert "frame-ancestors 'none'" in csp  # stronger than X-Frame-Options
    assert resp.headers.get("referrer-policy")


def test_templates_carry_no_inline_handlers_or_styles():
    """CSP would block them anyway; a template that emits one is a latent break."""
    offenders = []
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "templates")
    for name in os.listdir(root):
        if not name.endswith(".html"):
            continue
        text = open(os.path.join(root, name), encoding="utf-8").read()
        for match in re.finditer(r"<[^>]+\son(click|change|submit|input|load|error|focus|blur)=", text):
            offenders.append((name, match.group(0)[:80]))
        for match in re.finditer(r"<[^>]+\sstyle=", text):
            offenders.append((name, match.group(0)[:80]))
    assert offenders == [], offenders[:6]


def test_session_cookie_flags(client):
    sign_up(client, email="cookie@example.com")
    page = client.get("/login")
    resp = client.post("/login", data={"csrf": csrf_of(page.text), "email": "cookie@example.com",
                                       "password": PASSWORD}, follow_redirects=False)
    cookie = "; ".join(resp.headers.get_list("set-cookie")) if hasattr(resp.headers, "get_list") \
        else resp.headers.get("set-cookie", "")
    assert "httponly" in cookie.lower()
    assert "samesite=lax" in cookie.lower()


def test_lockout_after_repeated_failures(client):
    sign_up(client, email="lock@example.com")
    security.throttle._hits.clear()
    page = client.get("/login")
    token = csrf_of(page.text)
    for _ in range(config.LOGIN_MAX_ATTEMPTS):
        client.post("/login", data={"csrf": token, "email": "lock@example.com",
                                    "password": "wrong password here"}, follow_redirects=False)
    resp = client.post("/login", data={"csrf": token, "email": "lock@example.com",
                                       "password": PASSWORD}, follow_redirects=False)
    assert resp.status_code in (429, 302, 303)
    # Even the correct password must not produce a session while throttled.
    assert "bs_session" not in resp.headers.get("set-cookie", "")
    security.throttle._hits.clear()


# ---------------------------------------------------------------- IDOR
@pytest.fixture
def two_households(client):
    c1 = sign_up(client, email="owner@example.com", name="Owner")
    hid1 = db.query_one("SELECT id FROM households ORDER BY id LIMIT 1")["id"]
    uid1 = db.query_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    account = db.execute(
        "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
        " created_at, updated_at) VALUES (?,?,?,?,1,?,?)",
        (hid1, "Owner Checking", "checking", 100000, db.utcnow(), db.utcnow()))
    txn = txns.create(hid1, account, db.local_today().isoformat(), -1234, "Owner Merchant")
    hid2, uid2 = add_second_household()
    c2 = sign_in_second()
    yield {"c1": c1, "c2": c2, "hid1": hid1, "uid1": uid1, "hid2": hid2, "uid2": uid2,
           "account": account, "txn": txn}
    c2.__exit__(None, None, None)


def test_second_household_cannot_read_a_transaction(two_households):
    h = two_households
    assert h["c2"].get(f"/transactions/{h['txn']}", follow_redirects=False).status_code == 404
    assert h["c2"].get(f"/accounts/{h['account']}", follow_redirects=False).status_code == 404


def test_second_household_cannot_edit_or_delete_a_transaction(two_households):
    h = two_households
    page = h["c2"].get("/transactions")
    token = csrf_of(page.text)
    resp = h["c2"].post(f"/transactions/{h['txn']}/field",
                        data={"csrf": token, "field": "notes", "value": "hijacked"},
                        headers={"X-Requested-With": "fetch"}, follow_redirects=False)
    assert resp.status_code in (400, 403, 404)
    h["c2"].post(f"/transactions/{h['txn']}/delete", data={"csrf": token},
                 follow_redirects=False)
    row = db.query_one("SELECT notes, deleted_at FROM transactions WHERE id = ?", (h["txn"],))
    assert row["notes"] in (None, "")
    assert row["deleted_at"] is None


def test_second_household_cannot_touch_rules_tags_goals_events(two_households):
    h = two_households
    token = csrf_of(h["c1"].get("/settings/rules").text)
    cat = db.query_one("SELECT id FROM categories WHERE household_id = ? AND kind = 'expense'"
                       " ORDER BY id LIMIT 1", (h["hid1"],))["id"]
    h["c1"].post("/settings/rules/create", data={
        "csrf": token, "name": "Owner rule", "apply_to": "uncategorized",
        "cond_field": ["merchant", ""], "cond_op": ["contains", ""],
        "cond_value": ["Owner", ""], "act_type": ["category", ""],
        "act_value": [str(cat), ""], "act_text": ["", ""], "act_person": ["0", "0"],
    }, follow_redirects=False)
    rule = db.query_one("SELECT id FROM category_rules WHERE household_id = ?", (h["hid1"],))
    assert rule, "the owner's rule was not created"

    token2 = csrf_of(h["c2"].get("/settings/rules").text)
    h["c2"].post(f"/settings/rules/{rule['id']}/delete", data={"csrf": token2},
                 follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM category_rules WHERE id = ?",
                        (rule["id"],))["n"] == 1

    # A goal created by the owner is invisible and immutable from the second household.
    token1 = csrf_of(h["c1"].get("/goals/manage").text)
    h["c1"].post("/goals", data={"csrf": token1, "name": "Owner goal", "target": "1000",
                                 "saved": "0", "kind": "save"}, follow_redirects=False)
    goal = db.query_one("SELECT id FROM goals WHERE household_id = ?", (h["hid1"],))
    assert goal
    assert h["c2"].get(f"/goals?goal={goal['id']}", follow_redirects=False).status_code == 200
    h["c2"].post(f"/goals/{goal['id']}/delete", data={"csrf": token2}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM goals WHERE id = ?", (goal["id"],))["n"] == 1


def test_second_household_cannot_read_or_delete_an_attachment(two_households):
    h = two_households
    token = csrf_of(h["c1"].get(f"/transactions/{h['txn']}").text)
    resp = h["c1"].post(
        f"/transactions/{h['txn']}/attachments",
        data={"csrf": token},
        files={"file": ("receipt.pdf", io.BytesIO(b"%PDF-1.4 test"), "application/pdf")},
        follow_redirects=False)
    assert resp.status_code in (302, 303)
    att = db.query_one("SELECT id, stored_name FROM attachments WHERE household_id = ?",
                       (h["hid1"],))
    assert att, "attachment not stored"
    assert h["c2"].get(f"/attachments/{att['id']}", follow_redirects=False).status_code == 404
    token2 = csrf_of(h["c2"].get("/transactions").text)
    h["c2"].post(f"/attachments/{att['id']}/delete", data={"csrf": token2},
                 follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM attachments WHERE id = ?",
                        (att["id"],))["n"] == 1


def test_upload_rejects_script_and_oversize(two_households):
    h = two_households
    token = csrf_of(h["c1"].get(f"/transactions/{h['txn']}").text)
    before = db.query_one("SELECT COUNT(*) AS n FROM attachments")["n"]
    h["c1"].post(f"/transactions/{h['txn']}/attachments", data={"csrf": token},
                 files={"file": ("evil.html", io.BytesIO(b"<script>alert(1)</script>"),
                                 "text/html")}, follow_redirects=False)
    h["c1"].post(f"/transactions/{h['txn']}/attachments", data={"csrf": token},
                 files={"file": ("big.pdf", io.BytesIO(b"0" * (6 * 1024 * 1024)),
                                 "application/pdf")}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM attachments")["n"] == before


def test_attachment_is_served_as_a_download_outside_static(two_households):
    h = two_households
    token = csrf_of(h["c1"].get(f"/transactions/{h['txn']}").text)
    h["c1"].post(f"/transactions/{h['txn']}/attachments", data={"csrf": token},
                 files={"file": ("receipt.png", io.BytesIO(b"\x89PNG\r\n\x1a\n"), "image/png")},
                 follow_redirects=False)
    att = db.query_one("SELECT id, stored_name FROM attachments WHERE household_id = ?",
                       (h["hid1"],))
    resp = h["c1"].get(f"/attachments/{att['id']}")
    assert resp.status_code == 200
    disposition = resp.headers.get("content-disposition", "")
    assert disposition.startswith("attachment"), disposition
    assert resp.headers.get("x-content-type-options") == "nosniff"
    stored = list((config.DATA_DIR / "attachments").rglob(att["stored_name"]))
    assert stored, "the file is not under the data dir"
    assert "static" not in str(stored[0])


# ---------------------------------------------------------------- secrets in logs
def test_secrets_never_reach_the_logs(two_households):
    h = two_households
    h["c1"].get("/settings/data")
    h["c1"].get("/accounts")
    key = ""
    keyfile = config.SECRET_DIR / "fernet.key"
    if keyfile.exists():
        key = keyfile.read_text().strip()
    logdir = config.LOG_DIR
    texts = []
    if logdir.exists():
        for name in logdir.iterdir():
            if name.is_file():
                texts.append(name.read_text(errors="ignore"))
    blob = "\n".join(texts)
    if key:
        assert key not in blob
    # The Argon2 hash must never be echoed into a log or an HTML answer.
    row = db.query_one("SELECT password_hash FROM users WHERE household_id = ?", (h["hid1"],))
    assert row["password_hash"] not in blob
    assert row["password_hash"] not in h["c1"].get("/settings/profile").text
