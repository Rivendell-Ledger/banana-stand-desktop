"""One codebase, two editions: the switches, the guards and the key.

Everything here must hold with BANANA_EDITION=home and with =desktop; the CI matrix
runs the whole suite once per edition, so anything edition-specific is asserted as
"matches this edition", never as a single expected value.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, maintenance, plaid, recovery
from app.main import app

PASSWORD = "correct horse battery staple"
FIXTURES = Path(__file__).parent / "fixtures"


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "no csrf field"
    return match.group(1)


@pytest.fixture(autouse=True)
def clean_db():
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    for path in (config.SECRET_DIR / "fernet.key", maintenance.key_backup_path()):
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass
    db.migrate()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def sign_up(client):
    page = client.get("/setup")
    token = csrf_of(page.text)
    r = client.post("/setup", data={
        "csrf": token, "household": "The Stand", "name": "Alex",
        "password": PASSWORD, "password2": PASSWORD}, follow_redirects=False)
    if r.status_code in (302, 303):
        page = client.get("/")
        if page.status_code == 200 and 'name="csrf" value="' in page.text:
            return csrf_of(page.text)
    page = client.get("/login")
    token = csrf_of(page.text)
    client.post("/login", data={"csrf": token, "email": "alex", "password": PASSWORD},
                follow_redirects=False)
    return csrf_of(client.get("/").text)


# ---------------------------------------------------------------- the switches
def test_edition_is_one_of_two():
    assert config.EDITION in {"home", "desktop"}


def test_feature_switches_match_the_edition():
    f = config.features()
    if config.EDITION == "home":
        assert f["setup_wizard"] is False       # the household already exists
        assert f["updater"] is False            # git + systemd, not an installer
        assert f["bank_keys_screen"] is False   # keys come from the environment
        assert f["systemd_timers"] is True
        assert f["recovery_kit"] is True        # a second copy of the key matters here too
    else:
        assert f["setup_wizard"] is True
        assert f["updater"] is True
        assert f["bank_keys_screen"] is True
        assert f["systemd_timers"] is False


def test_chat_is_off_unless_the_extension_is_deployed():
    # The extension is private: a clean checkout must render every page without it.
    if "chat" not in config.EXTENSIONS or not (config.EXT_DIR / "chat" / "__init__.py").exists():
        assert config.features()["chat"] is False


def test_healthz_reports_the_edition(client):
    body = client.get("/healthz").json()
    assert body["edition"] == config.EDITION
    assert body["desktop"] is (config.EDITION == "desktop")
    assert body["app"] == "banana-stand"


# ---------------------------------------------------------------- edition gating
def test_wizard_routes_follow_the_edition(client):
    """A route that belongs to the other edition answers 404, not 500 and not a redirect."""
    for path in ("/setup/connect", "/setup/recovery"):
        code = client.get(path).status_code
        if config.features()["setup_wizard"]:
            assert code in (200, 303), path
        else:
            assert code == 404, path


def test_bank_keys_screen_follows_the_edition(client):
    code = client.get("/settings/plaid").status_code
    if config.features()["bank_keys_screen"]:
        assert code in (200, 303)
    else:
        assert code == 404


def test_settings_tabs_only_list_sections_this_edition_has(client):
    sign_up(client)
    page = client.get("/settings").text
    # The 2.0 shell renamed Bank Connections to Institutions and moved About into
    # Settings; both must still be reachable from the settings sub-navigation.
    assert "Institutions" in page and "About" in page
    assert ("Phone Access" in page) is config.features()["desktop_lan"]
    assert ("Updates" in page) is config.features()["updater"]


def test_recovery_kit_is_available_in_both_editions(client):
    sign_up(client)
    page = client.get("/settings?tab=bank").text
    assert "/settings/recovery" in page


# ---------------------------------------------------------------- the key
def test_a_key_is_never_minted_while_bank_rows_exist():
    db.execute(
        "INSERT INTO households(name, currency, timezone, buffer_cents, week_start, created_at)"
        " VALUES ('h','USD','America/New_York',0,6,?)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    db.execute(
        "INSERT INTO plaid_items(household_id, plaid_item_id, access_token_enc, created_at, updated_at)"
        " VALUES (?,?,?,?,?)", (hid, "item-1", "gAAAA-not-a-token", db.utcnow(), db.utcnow()))
    key = config.SECRET_DIR / "fernet.key"
    key.unlink(missing_ok=True)

    with pytest.raises(plaid.PlaidError):
        plaid.encrypt_token("access-production-abc")
    assert not key.exists(), "a missing key must never be replaced by a new one"


def test_first_install_still_creates_a_key():
    config.SECRET_DIR.mkdir(parents=True, exist_ok=True)
    (config.SECRET_DIR / "fernet.key").unlink(missing_ok=True)
    token = plaid.encrypt_token("access-production-abc")
    assert (config.SECRET_DIR / "fernet.key").exists()
    assert plaid.decrypt_token(token) == "access-production-abc"


def test_undecryptable_tokens_are_reported_not_rewritten(client):
    sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    plaid.encrypt_token("warm the key")
    db.execute(
        "INSERT INTO plaid_items(household_id, plaid_item_id, access_token_enc, created_at, updated_at)"
        " VALUES (?,?,?,?,?)", (hid, "item-1", "gAAAA-broken", db.utcnow(), db.utcnow()))
    assert plaid.undecryptable_tokens() == (1, 1)
    assert plaid.tokens_readable() is False
    body = client.get("/healthz").json()
    assert body["key_ok"] is False
    page = client.get("/").text
    assert "encryption key" in page, "a signed-in page must show the banner"
    # the stored bytes are untouched: nothing rewrote a token
    row = db.query_one("SELECT access_token_enc FROM plaid_items WHERE plaid_item_id = 'item-1'")
    assert row["access_token_enc"] == "gAAAA-broken"


# ---------------------------------------------------------------- migrations
def test_legacy_migration_names_are_recognised_not_rerun():
    """A desktop database recorded 018_password_hint..021_data_truth; the unified chain
    numbers the same work 018_ledger_integrity..021_password_hint. Neither may re-run."""
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("DELETE FROM schema_migrations")
        conn.executemany(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            [(v, db.utcnow()) for v in (
                "001_init", "002_accounts", "003_transactions", "004_plaid",
                "005_categories_rules_import", "006_budgets", "007_recurring",
                "008_portfolio", "009_goals", "010_btc_units", "011_plaid_holdings",
                "012_alert_dismissals", "013_recurring_series", "014_portfolio_and_varies",
                "015_budget_hidden", "016_market_bars", "017_account_tax_treatment",
                "018_password_hint", "019_ledger_integrity", "020_account_owner",
                "021_data_truth", "022_user_prefs", "023_transactions_p2",
                "024_p3_budget_reports", "025_accounts_investments",
                "026_p4b_recurring_goals_forecast", "027_p5_dashboard_notifications")])
    applied = db.migrate()
    # Only files newer than the recorded chain may run; the legacy names above must all
    # resolve to work already in the schema.
    assert [v for v in applied if v.split("_")[0] <= "028"] == [], \
        "every legacy name maps to a file already in the schema"
    assert "029_category_rules_action_types" in applied
    and_again = db.migrate()
    assert and_again == []


def test_a_column_that_already_exists_does_not_stop_startup():
    """A restore from a mid-upgrade backup leaves the schema ahead of schema_migrations."""
    with sqlite3.connect(config.DB_PATH) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        assert "password_hint" in columns
        conn.execute("DELETE FROM schema_migrations WHERE version = '021_password_hint'")
    applied = db.migrate()
    assert applied == []
    versions = db.migration_versions()
    assert "021_password_hint" in versions


def test_every_migration_file_is_recorded_after_a_fresh_migrate():
    files = {p.stem for p in config.MIGRATIONS_DIR.glob("*.sql")}
    assert files <= db.migration_versions()


# ---------------------------------------------------------------- backups
def test_the_daily_backup_carries_the_key():
    config.SECRET_DIR.mkdir(parents=True, exist_ok=True)
    key = plaid.ensure_key()
    target = maintenance.backup_to()
    copy = maintenance.key_backup_path()
    assert copy.exists(), "a database backup without the key cannot open a bank token"
    assert copy.read_bytes() == key.read_bytes()
    assert oct(copy.stat().st_mode & 0o777) == "0o600"
    assert oct(copy.parent.stat().st_mode & 0o777) == "0o700"
    assert target.exists()


# ---------------------------------------------------------------- recovery kit
def test_recovery_kit_exports_and_restores_the_key(client):
    sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    plaid.encrypt_token("warm the key")
    kit = recovery.export("a long enough passphrase", hid)
    assert "BANANA-STAND RECOVERY KIT" in kit
    # The kit is ciphertext: the key itself must never appear in the export.
    assert (config.SECRET_DIR / "fernet.key").read_text().strip() not in kit
    (config.SECRET_DIR / "fernet.key").unlink()
    recovery.import_kit(kit, "a long enough passphrase", hid)
    assert (config.SECRET_DIR / "fernet.key").exists()


# ---------------------------------------------------------------- route parity
def _app_routes() -> set[tuple[str, str]]:
    out = set()
    for route in app.routes:
        for method in (getattr(route, "methods", None) or ()):
            if method in ("HEAD", "OPTIONS"):
                continue
            out.add((method, route.path))
    return out


def test_every_route_of_the_old_server_app_still_exists():
    if config.EDITION != "home":
        pytest.skip("the old server tree is the home edition")
    legacy = {(r["method"], r["path"]) for r in json.loads(
        (FIXTURES / "routes_legacy_server.json").read_text())}
    assert legacy <= _app_routes()


def test_every_route_of_the_old_desktop_app_still_exists():
    if config.EDITION != "desktop":
        pytest.skip("the old desktop tree is the desktop edition")
    legacy = {(r["method"], r["path"]) for r in json.loads(
        (FIXTURES / "routes_legacy_desktop.json").read_text())}
    assert legacy <= _app_routes()


# GETs whose answer depends on a row this fresh database does not have: the old tree
# answered exactly the same 404, so parity is "not 500" for these, page-for-page.
_NEEDS_A_ROW = {"/plaid/review"}


def test_authed_pages_answer_for_every_legacy_get(client):
    """Path+method parity is not enough: an authed GET must not 500 on the moved page."""
    sign_up(client)
    legacy = json.loads((FIXTURES / "routes_legacy_server.json").read_text())
    for route in legacy:
        if route["method"] != "GET" or "{" in route["path"]:
            continue
        code = client.get(route["path"]).status_code
        if route["path"] in _NEEDS_A_ROW:
            assert code in (200, 303, 404), f"{route['path']} -> {code}"
        else:
            assert code in (200, 303), f"{route['path']} -> {code}"
