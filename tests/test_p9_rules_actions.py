"""2.0.2 — the rules table accepts every action the builder can write.

005 pinned `action_type` to four values; the P2 builder writes rename-merchant,
mark-reviewed and set-owner too, so those rules raised "CHECK constraint failed" and
were lost. Migration 029 rebuilds the table with all seven. These tests go through the
real builder route, not the module, because that is the path that was broken.
"""
import os
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db, rules
from app.main import app

PASSWORD = "correct horse battery staple"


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


def sign_up(client):
    page = client.get("/setup")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post("/setup", data={"csrf": token, "household": "The Banana Stand", "name": "Alex",
                                "email": "alex@example.com", "password": PASSWORD,
                                "password2": PASSWORD}, follow_redirects=False)


def _csrf(client):
    page = client.get("/settings/rules").text
    marker = 'name="csrf" value="'
    start = page.index(marker) + len(marker)
    return page[start:page.index('"', start)]


def add_account(client):
    page = client.get("/accounts/new")
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post("/accounts", data={"csrf": csrf, "type": "checking", "name": "Checking",
                                   "institution": "Test Bank", "mask": "0001",
                                   "balance": "5000.00", "credit_limit": "",
                                   "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    return db.query_one("SELECT id FROM accounts WHERE name = 'Checking'")["id"]


def insert(hid, account_id, cents, merchant, day, **extra):
    cols = {"household_id": hid, "account_id": account_id, "posted_on": day,
            "amount_cents": cents, "merchant": merchant,
            "created_at": db.utcnow(), "updated_at": db.utcnow(), **extra}
    marks = ",".join("?" for _ in cols)
    return db.execute(f"INSERT INTO transactions({','.join(cols)}) VALUES ({marks})",
                      tuple(cols.values()))


def _create(client, csrf, name, act_type, value="", text="", person="0", cond="Anything"):
    return client.post("/settings/rules/create", data={
        "csrf": csrf, "name": name, "apply_to": "uncategorized",
        "cond_field": ["merchant"], "cond_op": ["contains"], "cond_value": [cond],
        "act_type": [act_type], "act_value": [value], "act_text": [text], "act_person": [person],
    }, follow_redirects=False)


def test_builder_saves_a_rule_of_each_action_type(client):
    sign_up(client)
    csrf = _csrf(client)
    # Every action the builder offers. (The table also still accepts the legacy
    # 'transfer' action, which the UI stopped offering but old rules can carry.)
    cases = [
        ("category", "1", "", "0"),
        ("tag", "", "vacation", "0"),
        ("exclude", "", "", "0"),
        ("merchant", "", "Tidy Name", "0"),
        ("reviewed", "", "", "0"),
        ("owner", "", "", "1"),
    ]
    for kind, value, text, person in cases:
        r = _create(client, csrf, f"rule {kind}", kind, value, text, person)
        assert r.status_code in (302, 303), kind
        assert "error=" not in (r.headers.get("location") or ""), kind

    saved = {r["name"]: r for r in rules.list_rules(1)}
    assert set(saved) == {f"rule {k}" for k, *_ in cases}
    assert saved["rule merchant"]["actions"] == [{"type": "merchant", "value": "Tidy Name"}]
    assert saved["rule reviewed"]["action_type"] == "reviewed"
    assert saved["rule owner"]["action_value"] == "1"


def test_a_rename_rule_actually_renames_a_transaction(client):
    """The action type the CHECK used to refuse must also *run*."""
    sign_up(client)
    account = add_account(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    csrf = _csrf(client)
    today = db.local_today().isoformat()
    txn = insert(hid, account, -1200, "RAW DESCRIPTOR 123", today,
                 raw_merchant="RAW DESCRIPTOR 123", category_source="plaid")
    _create(client, csrf, "rename", "merchant", text="Tidy Name", cond="RAW DESCRIPTOR")
    rule = db.query_one("SELECT id FROM category_rules WHERE name = 'rename'")
    rules.run_history(hid, rule["id"])
    assert db.query_one("SELECT merchant FROM transactions WHERE id = ?", (txn,))["merchant"] == "Tidy Name"
    # The statement line is preserved, so the rename stays auditable.
    assert db.query_one("SELECT raw_merchant FROM transactions WHERE id = ?",
                        (txn,))["raw_merchant"] == "RAW DESCRIPTOR 123"


def _household():
    return db.execute("INSERT INTO households(name, currency, timezone, buffer_cents, week_start,"
                      " created_at) VALUES ('H','USD','America/New_York',0,6,?)", (db.utcnow(),))


def test_the_table_still_refuses_an_action_type_nobody_writes():
    hid = _household()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO category_rules(household_id, name, conditions_json, action_type,"
            " apply_to, created_at, updated_at) VALUES (?, 'bogus', '[]', 'bogus',"
            " 'uncategorized', ?, ?)", (hid, db.utcnow(), db.utcnow()))


def test_the_legacy_transfer_action_is_still_accepted():
    """005's four values must survive the rebuild; old rules keep working."""
    hid = _household()
    rule_id = db.execute(
        "INSERT INTO category_rules(household_id, name, conditions_json, action_type,"
        " apply_to, created_at, updated_at) VALUES (?, 'legacy transfer', '[]', 'transfer',"
        " 'all', ?, ?)", (hid, db.utcnow(), db.utcnow()))
    assert rules.get_rule(hid, rule_id)["action_type"] == "transfer"
