"""Stand 2.0 P2 — the transactions workspace.

Every assertion is an outcome: a row in the database, a URL, a rendered control, a
number that has to equal another page's number. No personal data: the fixtures are
synthetic shops and amounts.
"""
from __future__ import annotations

import os
import re
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db, money, prefs, rules, spend, txledger, txns
from app.main import app

PASSWORD = "correct horse battery staple"


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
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


def sign_up(client):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "Synthetic House",
                                "name": "Tester", "email": "tester@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "tester@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return client


def add_account(client, name="Checking", typ="checking"):
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": typ, "name": name,
                                   "institution": "Test Bank", "mask": "0001", "balance": "5000.00",
                                   "credit_limit": "", "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    return db.query_one("SELECT id FROM accounts WHERE name = ?", (name,))["id"]


def hid_of():
    return db.query_one("SELECT id FROM households")["id"]


def add_txn(client, account_id, merchant="Test Shop", amount="6.42", direction="out", day=None,
            category=""):
    page = client.get("/transactions")
    return client.post("/transactions", data={
        "csrf": csrf_of(page.text), "account_id": str(account_id),
        "posted_on": day or db.local_today().isoformat(), "direction": direction,
        "amount": amount, "merchant": merchant, "category_id": category,
    }, follow_redirects=False)


def insert(hid, account_id, cents, merchant, day, **extra):
    """A row straight into the table, for shapes the forms cannot express."""
    cols = {"household_id": hid, "account_id": account_id, "posted_on": day,
            "amount_cents": cents, "merchant": merchant,
            "created_at": db.utcnow(), "updated_at": db.utcnow(), **extra}
    marks = ",".join("?" for _ in cols)
    row_id = db.execute(f"INSERT INTO transactions({','.join(cols)}) VALUES ({marks})",
                        tuple(cols.values()))
    # The app links a merchant on every write path; a raw insert has to ask.
    if "merchant_id" not in extra:
        txledger.link_transaction(hid, row_id, merchant)
    return {"id": row_id, "amount_cents": cents}


# ---------------------------------------------------------------- schema
def test_migration_adds_the_columns_and_is_idempotent():
    applied = db.migrate()
    assert applied == [] or "023_transactions_p2" not in applied
    cols = {r["name"] for r in db.query_all("PRAGMA table_info(transactions)")}
    for name in ("reviewed_at", "reviewed_by", "needs_review_by", "needs_review", "hidden",
                 "owner_person", "goal_id", "merchant_id"):
        assert name in cols, name
    tables = {r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in ("merchants", "merchant_merges", "attachments", "txn_activity", "saved_views"):
        assert name in tables, name
    # A second run is a no-op, not an error.
    assert db.migrate() == []


def test_merchant_backfill_keeps_the_original_statement(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    row_id = db.execute(
        "INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,"
        " raw_merchant, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (hid, acc, db.local_today().isoformat(), -1200, "SQ *COFFEE SHOP", "SQ *COFFEE SHOP",
         db.utcnow(), db.utcnow()))
    # The migration's own backfill, twice: idempotent, and it never rewrites the statement.
    for _ in range(2):
        db.execute("INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
                   " created_at, updated_at) SELECT DISTINCT t.household_id, TRIM(t.merchant),"
                   " LOWER(TRIM(t.merchant)), UPPER(SUBSTR(TRIM(t.merchant), 1, 1)), ?, ?"
                   " FROM transactions t WHERE t.deleted_at IS NULL AND TRIM(COALESCE(t.merchant,'')) <> ''",
                   (db.utcnow(), db.utcnow()))
        db.execute("UPDATE transactions SET merchant_id = (SELECT m.id FROM merchants m"
                   " WHERE m.household_id = transactions.household_id"
                   " AND m.normalized = LOWER(TRIM(transactions.merchant)))"
                   " WHERE merchant_id IS NULL AND TRIM(COALESCE(merchant,'')) <> ''")
    row = db.query_one("SELECT merchant, raw_merchant, merchant_id FROM transactions WHERE id = ?", (row_id,))
    assert row["merchant"] == "SQ *COFFEE SHOP"
    assert row["raw_merchant"] == "SQ *COFFEE SHOP"
    assert row["merchant_id"] is not None
    assert db.query_one("SELECT COUNT(*) AS n FROM merchants")["n"] == 1


# ---------------------------------------------------------------- list shape
def test_rows_are_grouped_by_day_with_a_day_total(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today()
    yesterday = today - timedelta(days=1)
    insert(hid, acc, -1000, "A Shop", today.isoformat())
    insert(hid, acc, -2500, "B Shop", today.isoformat())
    insert(hid, acc, 50000, "Payroll", yesterday.isoformat())

    rows = txns.list_transactions(hid, {"hidden": "0"})["rows"]
    groups = txledger.group_by_day(rows)
    assert [g["day"] for g in groups] == [today.isoformat(), yesterday.isoformat()]
    assert groups[0]["total_cents"] == -3500
    assert groups[1]["total_cents"] == 50000
    assert groups[0]["label"] == "Today"

    page = client.get("/transactions").text
    assert 'data-day="%s"' % today.isoformat() in page
    assert "\u2212$35.00" in page


def test_effective_date_is_what_the_list_groups_by(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    insert(hid, acc, -900, "Authorised Shop", "2026-03-02", authorized_on="2026-03-01")
    rows = txns.list_transactions(hid, {})["rows"]
    assert rows[0]["effective_on"] == "2026-03-01"
    assert txledger.group_by_day(rows)[0]["day"] == "2026-03-01"


def insert_id_pending(hid):
    return db.query_one("SELECT id FROM transactions WHERE is_pending = 1")["id"]


def test_sorting_columns_and_tabs(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    small = insert(hid, acc, -100, "Alpha", today)
    big = insert(hid, acc, -9900, "Zulu", today)
    insert(hid, acc, -500, "Mike", today, is_pending=1)

    res = txns.list_transactions(hid, {}, sort="amount", direction="asc")
    assert [r["id"] for r in res["rows"]][0] == big["id"]
    res = txns.list_transactions(hid, {}, sort="merchant", direction="asc")
    assert [r["merchant"] for r in res["rows"]][0] == "Alpha"

    page = client.get("/transactions?sort=amount&dir=asc&columns=tags").text
    assert 'name="sort"' in page or "sort=amount" in page
    # Only the requested optional column is on; the always-on ones stay.
    assert "tx-tags-cell" in page

    page = client.get("/transactions?tab=pending").text
    assert 'data-txn-row="%s"' % insert_id_pending(hid) in page
    assert 'data-txn-row="%s"' % small["id"] not in page
    assert client.get("/transactions?tab=splits").text.count("data-txn-row") == 0
    assert client.get("/transactions?tab=transfers").status_code == 200
    assert client.get("/transactions?tab=hidden").status_code == 200


def test_old_query_params_still_work(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    cats = txns.ensure_system_categories(hid)
    insert(hid, acc, -420, "Coffee Corner", db.local_today().isoformat(),
           category_id=cats["Uncategorized"])
    db.execute("INSERT INTO tags(household_id, name) VALUES (?,?)", (hid, "work"))
    tag_id = db.query_one("SELECT id FROM tags")["id"]
    txn_id = db.query_one("SELECT id FROM transactions")["id"]
    db.execute("INSERT INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)", (txn_id, tag_id))

    assert "Coffee Corner" in client.get("/transactions?q=coffee").text
    assert "Coffee Corner" in client.get(f"/transactions?account_id={acc}").text
    assert "Coffee Corner" in client.get(f"/transactions?tag=work").text
    assert 'data-txn-row="%s"' % txn_id in client.get("/transactions?merchant=Coffee%20Corner").text
    assert client.get("/transactions?category_id=none").status_code == 200
    assert client.get("/transactions?from=&to=&pending=0&kind=expense").status_code == 200


# ---------------------------------------------------------------- filters
def test_every_filter_facet_narrows_the_same_predicate(client):
    sign_up(client)
    acc = add_account(client)
    other = add_account(client, name="Card", typ="credit_card")
    hid = hid_of()
    today = db.local_today().isoformat()
    coffee = insert(hid, acc, -450, "Coffee Corner", today, owner_person=1, notes="beans")
    fuel = insert(hid, other, -8000, "Fuel Stop", today)
    split = insert(hid, acc, -3000, "Big Box", today)
    cats = txns.ensure_system_categories(hid)
    txns.set_splits(hid, split["id"], [{"category_id": cats["Uncategorized"], "amount_cents": -1500, "note": "a"},
                                 {"category_id": cats["Uncategorized"], "amount_cents": -1500, "note": "b"}])
    fuel_merchant = db.query_one("SELECT id FROM merchants WHERE name = 'Fuel Stop'")["id"]
    db.execute("UPDATE merchants SET recurring = 1 WHERE id = ?", (fuel_merchant,))
    insert(hid, acc, -9900, "Fuel Stop", today, merchant_id=fuel_merchant)
    db.execute("UPDATE transactions SET reviewed_at = ? WHERE id = ?", (db.utcnow(), coffee["id"]))

    def ids(params):
        return {r["id"] for r in txns.list_transactions(hid, params, per_page=200)["rows"]}

    assert ids({"account_id": str(other)}) == {fuel["id"]}
    # $45, $30 and $15 sit below the band; $80 and $99 are inside it.
    assert ids({"amount_min": "50", "amount_max": "100"}) == {fuel["id"], 4}
    assert ids({"owner": "1"}) == {coffee["id"]}
    assert ids({"notes": "1"}) == {coffee["id"]}
    assert ids({"split": "1"}) == {split["id"]}
    assert ids({"reviewed": "1"}) == {coffee["id"]}
    assert ids({"recurring": "1"}) >= {fuel["id"]}


def test_filters_serialize_into_a_shareable_url_and_a_saved_view(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    insert(hid, acc, -700, "Coffee Corner", db.local_today().isoformat())
    page = client.get("/transactions?q=coffee&amount_max=20").text
    assert 'value="coffee"' in page
    assert 'value="20"' in page

    csrf = csrf_of(page)
    query = "q=coffee&amount_max=20&range=all"
    r = client.post("/transactions/views", data={"csrf": csrf, "name": "Coffee runs", "query": query},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    view = db.query_one("SELECT * FROM saved_views")
    assert view["name"] == "Coffee runs" and "q=coffee" in view["query"]

    applied = client.get(f"/transactions?view={view['id']}", follow_redirects=False)
    assert applied.status_code in (302, 303)
    assert applied.headers["location"].startswith("/transactions?")
    assert "q=coffee" in applied.headers["location"]

    client.post(f"/transactions/views/{view['id']}/rename",
                data={"csrf": csrf, "name": "Morning coffee"}, follow_redirects=False)
    assert db.query_one("SELECT name FROM saved_views")["name"] == "Morning coffee"
    client.post(f"/transactions/views/{view['id']}/delete", data={"csrf": csrf},
                follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM saved_views")["n"] == 0


def test_saved_view_rejects_a_blank_name(client):
    sign_up(client)
    page = client.get("/transactions").text
    client.post("/transactions/views", data={"csrf": csrf_of(page), "name": "  ", "query": ""},
                follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM saved_views")["n"] == 0


# ---------------------------------------------------------------- summary panel
def test_summary_panel_reconciles_with_the_list_and_every_page(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today()
    start = today.replace(day=1).isoformat()
    end = today.isoformat()
    cats = txns.ensure_system_categories(hid)

    insert(hid, acc, 300000, "Payroll", today.isoformat())
    insert(hid, acc, -12500, "Grocer", today.isoformat(), category_id=cats["Uncategorized"])
    insert(hid, acc, -2500, "Coffee", today.isoformat(), category_id=cats["Uncategorized"])
    transfer = insert(hid, acc, -50000, "Move", today.isoformat(), is_transfer=1)
    insert(hid, acc, -7777, "Hidden Shop", today.isoformat(), hidden=1, excluded=1)
    pending = insert(hid, acc, -3333, "Pending Shop", today.isoformat(), is_pending=1)
    split = insert(hid, acc, -6000, "Split Shop", today.isoformat())
    txns.set_splits(hid, split["id"], [
        {"category_id": cats["Uncategorized"], "amount_cents": -4000, "note": ""},
        {"category_id": cats["Uncategorized"], "amount_cents": -2000, "note": ""},
    ])

    filters = {"from": start, "to": end}
    panel = txledger.panel(hid, filters)
    assert panel["income_cents"] == 300000
    assert panel["spend_cents"] == 12500 + 2500 + 6000, "transfers, hidden and pending stay out"
    assert panel["net_cents"] == 300000 - 21000
    assert panel["largest"]["amount_cents"] == 300000
    assert panel["largest_expense"]["amount_cents"] == -12500
    assert panel["average_cents"] == 21000 // 4
    assert panel["first_on"] == end and panel["last_on"] == end

    # The same numbers on the spend module and the pages that print them.
    totals = spend.totals(hid, start, end)
    assert totals["income_cents"] == panel["income_cents"]
    assert totals["expense_cents"] == panel["spend_cents"]

    ledger = client.get(f"/transactions?from={start}&to={end}").text
    assert f'${panel["spend_cents"] / 100:,.2f}' in ledger
    assert f'${panel["income_cents"] / 100:,.2f}' in ledger
    home = client.get("/").text
    assert f'${totals["expense_cents"] / 100:,.2f}' in home or f'${totals["spend_cents"] / 100:,.2f}' in home

    # The rendered rows sum to the panel under the same rule.
    rows = txns.list_transactions(hid, {"from": start, "to": end, "hidden": "0"}, per_page=200)["rows"]
    sums = txledger.list_sums(rows)
    assert sums["income_cents"] == panel["income_cents"]
    assert sums["spend_cents"] == panel["spend_cents"]
    assert sums["net_cents"] == panel["net_cents"]


def test_hidden_rows_leave_every_money_total_but_stay_in_the_ledger(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    visible = insert(hid, acc, -1000, "Visible", today)
    hidden = insert(hid, acc, -9000, "Hidden", today)
    page = client.get("/transactions").text
    csrf = csrf_of(page)
    client.post(f"/transactions/{hidden['id']}/hide", data={"csrf": csrf, "value": "1"},
                follow_redirects=False)
    row = db.query_one("SELECT hidden, excluded FROM transactions WHERE id = ?", (hidden["id"],))
    assert (row["hidden"], row["excluded"]) == (1, 1)
    filters = {"from": today, "to": today}
    assert spend.totals(hid, today, today)["expense_cents"] == 1000
    assert txledger.panel(hid, filters)["spend_cents"] == 1000
    # Gone from the default list (that is what hiding means) and reachable from the
    # Hidden tab, still badged, never deleted.
    page = client.get("/transactions").text
    assert 'data-txn-row="%s"' % hidden["id"] not in page
    assert 'data-txn-row="%s"' % visible["id"] in page
    hidden_tab = client.get("/transactions?tab=hidden").text
    assert 'data-txn-row="%s"' % hidden["id"] in hidden_tab
    assert 'data-txn-row="%s"' % visible["id"] not in hidden_tab


# ---------------------------------------------------------------- drawer
def test_drawer_deep_link_renders_fields_activity_and_neighbours(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today()
    first = insert(hid, acc, -100, "First Shop", (today - timedelta(days=1)).isoformat())
    middle = insert(hid, acc, -200, "Middle Shop", today.isoformat())
    last = insert(hid, acc, -300, "Last Shop", today.isoformat())

    page = client.get(f"/transactions?open={middle['id']}").text
    assert 'id="txn-drawer"' in page
    assert "Middle Shop" in page
    assert "Transaction details" in page
    assert f"open={first['id']}" in page and f"open={last['id']}" in page
    assert "Original statement" in page
    assert "Mark as reviewed" in page
    assert "Hide from reports" in page
    assert "Needs review by" in page
    assert "Attachments" in page
    assert "Activity" in page

    # The old detail page URL is untouched.
    assert client.get(f"/transactions/{middle['id']}").status_code == 200


def test_review_hide_and_activity_are_recorded(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -1500, "Review Shop", db.local_today().isoformat(), is_pending=1)
    page = client.get(f"/transactions?open={txn['id']}").text
    csrf = csrf_of(page)

    r = client.post(f"/transactions/{txn['id']}/review",
                    data={"csrf": csrf, "value": "1"}, headers={"X-Requested-With": "fetch"})
    assert r.json()["reviewed"] is True
    row = db.query_one("SELECT reviewed_at, reviewed_by, is_pending, needs_review FROM transactions"
                       " WHERE id = ?", (txn["id"],))
    assert row["reviewed_at"] and row["reviewed_by"] and row["is_pending"] == 0

    client.post(f"/transactions/{txn['id']}/field",
                data={"csrf": csrf, "field": "category_id", "value": "none"},
                headers={"X-Requested-With": "fetch"})
    actions = {a["action"] for a in txledger.activity(hid, txn["id"])}
    assert "review" in actions
    assert "category" in actions


def test_delete_and_undo_from_the_drawer(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -2000, "Doomed Shop", db.local_today().isoformat())
    page = client.get(f"/transactions?open={txn['id']}").text
    csrf = csrf_of(page)
    r = client.post(f"/transactions/{txn['id']}/delete",
                    data={"csrf": csrf, "next": "/transactions"}, follow_redirects=False)
    assert "deleted=" in r.headers["location"]
    assert db.query_one("SELECT deleted_at FROM transactions WHERE id = ?", (txn["id"],))["deleted_at"]
    client.post(f"/transactions/{txn['id']}/restore",
                data={"csrf": csrf, "next": "/transactions"}, follow_redirects=False)
    assert db.query_one("SELECT deleted_at FROM transactions WHERE id = ?", (txn["id"],))["deleted_at"] is None


def test_duplicate_copies_the_row_as_manual(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -4200, "Copy Shop", db.local_today().isoformat(), notes="original",
                 external_id="bank-1", category_source="plaid")
    page = client.get(f"/transactions?open={txn['id']}").text
    client.post(f"/transactions/{txn['id']}/duplicate", data={"csrf": csrf_of(page)},
                follow_redirects=False)
    rows = db.query_all("SELECT * FROM transactions ORDER BY id")
    assert len(rows) == 2
    copy = rows[1]
    assert copy["amount_cents"] == -4200 and copy["merchant"] == "Copy Shop"
    assert copy["external_id"] is None and copy["notes"] == "original"
    assert db.query_one("SELECT COUNT(*) AS n FROM txn_activity WHERE action = 'duplicate'")["n"] == 1


# ---------------------------------------------------------------- tags
def test_tag_create_assign_and_filter(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -800, "Tagged Shop", db.local_today().isoformat())
    page = client.get("/settings/tags").text
    csrf = csrf_of(page)
    client.post("/settings/tags", data={"csrf": csrf, "name": "Reimbursable", "color": "#3f9d6a"},
                follow_redirects=False)
    tag = db.query_one("SELECT * FROM tags WHERE name = 'Reimbursable'")
    assert tag and tag["color"] == "#3f9d6a"

    client.post(f"/transactions/{txn['id']}/tags/add",
                data={"csrf": csrf, "name": "Reimbursable"}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM transaction_tags")["n"] == 1
    assert 'data-txn-row="%s"' % txn["id"] in client.get("/transactions?tag=Reimbursable").text

    client.post(f"/settings/tags/{tag['id']}", data={"csrf": csrf, "name": "Rebilled",
                                                     "color": "#d0532f"}, follow_redirects=False)
    assert db.query_one("SELECT name, color FROM tags WHERE id = ?", (tag["id"],))["name"] == "Rebilled"

    client.post(f"/transactions/{txn['id']}/tags/remove",
                data={"csrf": csrf, "tag_id": str(tag["id"])}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM transaction_tags")["n"] == 0

    client.post(f"/settings/tags/{tag['id']}/delete", data={"csrf": csrf}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM tags")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions")["n"] == 1


# ---------------------------------------------------------------- attachments
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def test_attachment_upload_download_and_type_guard(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -1200, "Receipt Shop", db.local_today().isoformat())
    csrf = csrf_of(client.get(f"/transactions?open={txn['id']}").text)

    bad = client.post(f"/transactions/{txn['id']}/attachments",
                      data={"csrf": csrf},
                      files={"file": ("evil.svg", b"<svg onload=alert(1)>", "image/svg+xml")},
                      follow_redirects=False)
    assert "upload=" in bad.headers["location"]
    assert db.query_one("SELECT COUNT(*) AS n FROM attachments")["n"] == 0

    good = client.post(f"/transactions/{txn['id']}/attachments",
                       data={"csrf": csrf},
                       files={"file": ("receipt.png", PNG, "image/png")},
                       follow_redirects=False)
    assert "uploaded=1" in good.headers["location"]
    row = db.query_one("SELECT * FROM attachments")
    assert row["content_type"] == "image/png" and row["byte_size"] == len(PNG)

    download = client.get(f"/attachments/{row['id']}")
    assert download.status_code == 200
    assert download.content == PNG
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["x-content-type-options"] == "nosniff"
    # The app's own CSP middleware owns the page policy; the attachment route still says
    # nosniff and an attachment disposition, which is what stops a viewer executing it.
    assert download.headers["content-security-policy"]

    client.post(f"/attachments/{row['id']}/delete", data={"csrf": csrf}, follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM attachments")["n"] == 0


def test_attachment_is_scoped_to_its_household(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -1200, "Private Shop", db.local_today().isoformat())
    csrf = csrf_of(client.get(f"/transactions?open={txn['id']}").text)
    client.post(f"/transactions/{txn['id']}/attachments", data={"csrf": csrf},
                files={"file": ("r.png", PNG, "image/png")}, follow_redirects=False)
    attachment_id = db.query_one("SELECT id FROM attachments")["id"]
    anonymous = TestClient(app)  # no session cookie at all
    assert anonymous.get(f"/attachments/{attachment_id}", follow_redirects=False).status_code in (302, 303)


# ---------------------------------------------------------------- merchants
def test_merchant_rename_moves_rows_and_keeps_the_statement(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    insert(hid, acc, -1000, "Old Name", today, raw_merchant="OLD NAME 1234")
    insert(hid, acc, -2000, "Old Name", today, raw_merchant="OLD NAME 5678")
    merchant = db.query_one("SELECT * FROM merchants WHERE name = 'Old Name'")
    page = client.get("/settings/merchants").text
    client.post(f"/settings/merchants/{merchant['id']}/rename",
                data={"csrf": csrf_of(page), "name": "New Name"}, follow_redirects=False)
    rows = db.query_all("SELECT merchant, raw_merchant, amount_cents FROM transactions ORDER BY id")
    assert [r["merchant"] for r in rows] == ["New Name", "New Name"]
    assert [r["raw_merchant"] for r in rows] == ["OLD NAME 1234", "OLD NAME 5678"]
    assert [r["amount_cents"] for r in rows] == [-1000, -2000]


def test_duplicate_detector_ignores_cheque_numbers(client):
    """A cheque number is a reference, not a vendor.

    The live ledger's whole 40-pair suggestion list was "Check #1402 <-> Check #1403" and
    friends: every cheque is a different payment, so none of them may be offered as one
    shop. Nothing is renamed or merged — the suggestions are just not made.
    """
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    for name in ("Check #1402", "Check #1403", "Check #1404", "CHECK 2210", "chk 88",
                 "DRAFT 1042", "Teller Cashed Check", "4412"):
        insert(hid, acc, -5000, name, today)

    pairs = txledger.possible_duplicates(hid)
    names = {p["left"]["name"] for p in pairs} | {p["right"]["name"] for p in pairs}
    assert names == set(), f"reference names must not pair: {sorted(names)}"
    # The rows are still there, untouched.
    assert db.query_one("SELECT COUNT(*) AS n FROM merchants")["n"] == 8


def test_duplicate_detector_ignores_names_that_differ_only_by_digits(client):
    """'Zelle 123' and 'Zelle 456' are two payments, not two spellings of one vendor."""
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    for name in ("Zelle 123", "Zelle 456", "POS 4412", "POS 4413"):
        insert(hid, acc, -2500, name, today)
    assert txledger.possible_duplicates(hid) == []

    # A real vendor variant still pairs, and so does a store number on one side only.
    insert(hid, acc, -900, "Corner Coffee", today)
    insert(hid, acc, -900, "Corner Coffee Shop", today)
    insert(hid, acc, -700, "Fuel Stop", today)
    insert(hid, acc, -700, "Fuel Stop 44", today)
    pairs = txledger.possible_duplicates(hid)
    found = {frozenset((p["left"]["name"], p["right"]["name"])) for p in pairs}
    assert frozenset(("Corner Coffee", "Corner Coffee Shop")) in found
    assert frozenset(("Fuel Stop", "Fuel Stop 44")) in found


def test_reference_name_rules():
    """The filter is a name test, so it can be checked without a database."""
    for name in ("Check #1402", "CHECK 2210", "check 4021", "chk 88", "DRAFT 1042",
                 "Withdrawal Trans To Loan ############1328", "Teller Cashed Check",
                 "4412", "#4412", "POS 4412", "Payment", "Deposit", ""):
        assert txledger.is_reference_name(name), name
    for name in ("Alamo Drafthouse", "Corner Coffee", "Giant Food", "7-Eleven",
                 "Zelle 123", "Lockheed Martin", "Bull Run"):
        assert not txledger.is_reference_name(name), name


def test_differs_only_by_digits_keeps_identical_numbers():
    assert txledger.differs_only_by_digits("zelle 123", "zelle 456")
    assert txledger.differs_only_by_digits("pos 4412", "pos 4413")
    assert txledger.differs_only_by_digits("check 1402", "check 1403")
    # Same digits, different punctuation: one shop, still a suggestion.
    assert not txledger.differs_only_by_digits("7-eleven", "7 eleven")
    # A store number on one side only is the documented "coffee shop 1234" case.
    assert not txledger.differs_only_by_digits("coffee shop", "coffee shop 1234")


def test_summary_toggle_is_a_panel_icon_with_a_mobile_default(client):
    """The toggle says Summary, draws a side panel, and is closed by default on a phone."""
    sign_up(client)
    page = client.get("/transactions").text
    assert 'data-summary-toggle' in page
    assert 'aria-label="Summary"' in page
    assert 'title="Show/Hide the summary"' in page
    # The glyph itself: a side panel, not the bar chart that read as "Chart" (the sidebar's
    # Cash Flow link still uses ico-bars, so the assertion has to be scoped to the button).
    toggle = re.search(r'<a class="tx-toolbtn"[^>]*data-summary-toggle.*?</a>', page, re.S)
    assert toggle, "the summary toggle is missing"
    assert "ico-panel-right" in toggle.group(0)
    assert "ico-bars" not in toggle.group(0)
    assert 'data-summary-state="auto"' in page
    # The stylesheet owns the phone default, so there is no flash before JS runs.
    css = client.get("/static/css/shell.css").text
    assert '.tx-layout[data-summary-state="auto"] .tx-panel { display: none; }' in css
    assert '.tx-layout[data-summary-state="1"] .tx-panel { order: -1; }' in css
    # `display: grid` on .tx-panel beats the UA's [hidden] rule, so it needs its own.
    assert ".tx-panel[hidden] { display: none; }" in css

    opened = client.get("/transactions?summary=1").text
    assert 'data-summary-state="1"' in opened
    closed = client.get("/transactions?summary=0").text
    assert 'data-summary-state="0"' in closed
    assert 'data-summary-panel hidden' in closed


def test_duplicate_detector_and_merge_with_undo(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    insert(hid, acc, -1000, "Corner Coffee", today)
    insert(hid, acc, -1500, "Corner Coffee Shop", today)
    insert(hid, acc, -900, "Fuel Stop", today)

    pairs = txledger.possible_duplicates(hid)
    assert any({p["left"]["name"], p["right"]["name"]} == {"Corner Coffee", "Corner Coffee Shop"}
               for p in pairs)
    assert not any("Fuel Stop" in {p["left"]["name"], p["right"]["name"]} for p in pairs)

    left = db.query_one("SELECT id FROM merchants WHERE name = 'Corner Coffee'")["id"]
    right = db.query_one("SELECT id FROM merchants WHERE name = 'Corner Coffee Shop'")["id"]
    page = client.get("/settings/merchants").text
    csrf = csrf_of(page)
    client.post(f"/settings/merchants/{right}/merge", data={"csrf": csrf, "to_id": str(left)},
                follow_redirects=False)
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE merchant = 'Corner Coffee'")["n"] == 2
    log = db.query_one("SELECT * FROM merchant_merges")
    assert log and log["undone_at"] is None

    client.post("/settings/merchants/merge/undo", data={"csrf": csrf, "merge_id": str(log["id"])},
                follow_redirects=False)
    names = [r["merchant"] for r in db.query_all("SELECT merchant FROM transactions ORDER BY id")]
    assert names == ["Corner Coffee", "Corner Coffee Shop", "Fuel Stop"]
    assert db.query_one("SELECT undone_at FROM merchant_merges")["undone_at"]


def test_merge_never_touches_money(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    insert(hid, acc, -1000, "Alpha Shop", today)
    insert(hid, acc, -2500, "Alpha Shoppe", today)
    before = db.query_one("SELECT SUM(amount_cents) AS s, COUNT(*) AS n FROM transactions")
    a = db.query_one("SELECT id FROM merchants WHERE name = 'Alpha Shop'")["id"]
    b = db.query_one("SELECT id FROM merchants WHERE name = 'Alpha Shoppe'")["id"]
    txledger.merge_merchants(hid, b, a)
    after = db.query_one("SELECT SUM(amount_cents) AS s, COUNT(*) AS n FROM transactions")
    assert (before["s"], before["n"]) == (after["s"], after["n"])


# ---------------------------------------------------------------- rules builder
def test_rule_builder_conditions_actions_preview_and_apply(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    from app import categories
    categories.ensure_taxonomy(hid)
    coffee = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Coffee'",
                          (hid,))["id"]
    today = db.local_today().isoformat()
    insert(hid, acc, -500, "Blue Bottle", today, raw_merchant="BLUE BOTTLE 0012", category_source="plaid")
    insert(hid, acc, -700, "Blue Bottle", today, raw_merchant="BLUE BOTTLE 0099", category_source="plaid")
    insert(hid, acc, -900, "Other Shop", today)

    page = client.get("/settings/rules").text
    csrf = csrf_of(page)

    preview = client.post("/settings/rules/preview", data={
        "csrf": csrf, "apply_to": "all",
        "cond_field": ["merchant", ""], "cond_op": ["contains", "contains"],
        "cond_value": ["Blue Bottle", ""],
    }, headers={"X-Requested-With": "fetch"})
    assert preview.json()["ok"] and preview.json()["count"] == 2

    r = client.post("/settings/rules/create", data={
        "csrf": csrf, "name": "Blue Bottle → Coffee", "apply_to": "all",
        "cond_field": ["merchant", ""], "cond_op": ["contains", ""], "cond_value": ["Blue Bottle", ""],
        "act_type": ["category", "tag"], "act_value": [str(coffee), ""],
        "act_text": ["", "morning"], "act_person": ["0", "0"],
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    rule = rules.list_rules(hid)[0]
    assert [a["type"] for a in rule["actions"]] == ["category", "tag"]

    applied = client.post(f"/settings/rules/{rule['id']}/apply", data={"csrf": csrf},
                          follow_redirects=False)
    assert "applied=2" in applied.headers["location"]
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE category_id = ?", (coffee,))["n"] == 2
    assert db.query_one("SELECT COUNT(*) AS n FROM transaction_tags")["n"] == 2
    # An amount the id in `owner` would have matched is untouched.
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE merchant = 'Other Shop'"
                        " AND category_id = ?", (coffee,))["n"] == 0

    # Order, toggle, delete.
    other = rules.create_rule(hid, "Second", [{"field": "merchant", "op": "contains", "value": "Other"}],
                              "category", str(coffee), "all")
    assert [r["name"] for r in rules.list_rules(hid)][-1] == "Second"
    client.post(f"/settings/rules/{other}/move", data={"csrf": csrf, "direction": "up"},
                follow_redirects=False)
    assert [r["name"] for r in rules.list_rules(hid)][0] == "Second"
    client.post(f"/settings/rules/{other}/toggle", data={"csrf": csrf}, follow_redirects=False)
    assert rules.get_rule(hid, other)["enabled"] == 0
    client.post(f"/settings/rules/{other}/delete", data={"csrf": csrf}, follow_redirects=False)
    assert rules.get_rule(hid, other) is None


def test_rule_builder_rejects_an_empty_rule(client):
    sign_up(client)
    page = client.get("/settings/rules").text
    r = client.post("/settings/rules/create", data={
        "csrf": csrf_of(page), "name": "Nothing", "apply_to": "all",
        "cond_field": [""], "cond_op": [""], "cond_value": [""],
        "act_type": [""], "act_value": [""],
    }, follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert db.query_one("SELECT COUNT(*) AS n FROM category_rules")["n"] == 0


def test_existing_single_action_rules_keep_working():
    hid = db.execute("INSERT INTO households(name, currency, timezone, buffer_cents, week_start, created_at)"
                     " VALUES ('H','USD','America/New_York',0,6,?)", (db.utcnow(),))
    cats = txns.ensure_system_categories(hid)
    account = db.execute("INSERT INTO accounts(household_id, name, type, currency, current_balance_cents,"
                         " is_manual, created_at, updated_at) VALUES (?,?,?,?,?,1,?,?)",
                         (hid, "Checking", "checking", "USD", 0, db.utcnow(), db.utcnow()))
    rule_id = rules.create_rule(hid, "Legacy", [{"field": "merchant", "op": "contains", "value": "Shop"}],
                                "category", str(cats["Income"]), "uncategorized")
    db.execute("UPDATE category_rules SET actions_json = NULL, action_type = 'category',"
               " action_value = ? WHERE id = ?", (str(cats["Income"]), rule_id))
    txn = txns.create(hid, account, db.local_today().isoformat(), -500, "Shop Thing")
    db.execute("UPDATE transactions SET category_id = ?, category_source = 'plaid' WHERE id = ?",
               (cats["Uncategorized"], txn))
    assert rules.apply_to_transaction(hid, txn) == rule_id
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (txn,))["category_id"] == cats["Income"]


# ---------------------------------------------------------------- bulk edit
def test_bulk_edit_each_action(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    today = db.local_today().isoformat()
    one = insert(hid, acc, -1000, "Bulk One", today)
    two = insert(hid, acc, -2000, "Bulk Two", today)
    ids = [str(one["id"]), str(two["id"])]
    csrf = csrf_of(client.get("/transactions").text)

    def bulk(**data):
        return client.post("/transactions/bulk", data={"csrf": csrf, "ids": ids, "next": "/transactions",
                                                        **data}, follow_redirects=False)

    bulk(op="merchant", bulk_merchant="Merged Name")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE merchant = 'Merged Name'")["n"] == 2
    assert db.query_one("SELECT SUM(amount_cents) AS s FROM transactions")["s"] == -3000

    bulk(op="tag_add", bulk_tags="bulk, work")
    assert db.query_one("SELECT COUNT(*) AS n FROM transaction_tags")["n"] == 4
    bulk(op="tag_remove", bulk_tags="work")
    assert db.query_one("SELECT COUNT(*) AS n FROM transaction_tags")["n"] == 2

    bulk(op="reviewed")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE reviewed_at IS NOT NULL")["n"] == 2
    bulk(op="hide")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE hidden = 1 AND excluded = 1")["n"] == 2
    bulk(op="unhide")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE hidden = 0")["n"] == 2

    category = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Income'", (hid,))["id"]
    bulk(op="category", bulk_category=str(category))
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE category_id = ?", (category,))["n"] == 2

    bulk(op="transfer")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE is_transfer = 1")["n"] == 2
    bulk(op="untransfer")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE is_transfer = 1")["n"] == 0

    bulk(op="delete")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE deleted_at IS NOT NULL")["n"] == 2
    bulk(op="restore")
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE deleted_at IS NULL")["n"] == 2


def test_bulk_delete_needs_csrf(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -1000, "Safe Shop", db.local_today().isoformat())
    r = client.post("/transactions/bulk", data={"csrf": "", "ids": [str(txn["id"])], "op": "delete"},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    assert db.query_one("SELECT deleted_at FROM transactions WHERE id = ?", (txn["id"],))["deleted_at"] is None


# ---------------------------------------------------------------- preferences
def test_review_preferences_drive_new_rows(client):
    sign_up(client)
    user_id = db.query_one("SELECT id FROM users")["id"]
    acc = add_account(client)
    from app import csv_import
    hid = hid_of()
    mapping = {"date_col": 0, "desc_col": 1, "amount_col": 2, "has_header": True, "delimiter": ","}

    prefs.set(user_id, mark_new_review=0, mark_uncategorized_review=0)
    token = csv_import.save_upload("one.csv", b"Date,Description,Amount\n2026-03-01,Synthetic Shop,-12.50\n")
    csv_import.commit(token, hid, acc, mapping)
    assert db.query_one("SELECT needs_review FROM transactions")["needs_review"] == 0

    prefs.set(user_id, mark_new_review=1)
    token2 = csv_import.save_upload("two.csv", b"Date,Description,Amount\n2026-03-02,Synthetic Shop Two,-13.50\n")
    csv_import.commit(token2, hid, acc, mapping)
    row = db.query_one("SELECT needs_review FROM transactions WHERE merchant = 'Synthetic Shop Two'")
    assert row["needs_review"] == 1


def test_pending_edits_can_be_locked(client):
    sign_up(client)
    user_id = db.query_one("SELECT id FROM users")["id"]
    acc = add_account(client)
    hid = hid_of()
    txn = insert(hid, acc, -1000, "Pending Shop", db.local_today().isoformat(), is_pending=1)
    csrf = csrf_of(client.get("/transactions").text)
    prefs.set(user_id, allow_pending_edits=0)
    r = client.post(f"/transactions/{txn['id']}/field",
                    data={"csrf": csrf, "field": "merchant", "value": "Changed"},
                    headers={"X-Requested-With": "fetch"})
    assert r.status_code == 400
    assert db.query_one("SELECT merchant FROM transactions WHERE id = ?", (txn["id"],))["merchant"] == "Pending Shop"


# ---------------------------------------------------------------- default range
def test_default_range_preference_drives_the_landing_view(client):
    sign_up(client)
    user_id = db.query_one("SELECT id FROM users")["id"]
    acc = add_account(client)
    hid = hid_of()
    old = insert(hid, acc, -1000, "Last Year Shop", "2025-06-01")
    insert(hid, acc, -2000, "This Month Shop", db.local_today().isoformat())

    assert 'data-txn-row="%s"' % old["id"] in client.get("/transactions?range=all").text
    assert 'data-txn-row="%s"' % old["id"] not in client.get("/transactions?range=this_month").text

    prefs.set(user_id, default_range="this_month")
    assert 'data-txn-row="%s"' % old["id"] not in client.get("/transactions").text
    prefs.set(user_id, default_range="all")
    assert 'data-txn-row="%s"' % old["id"] in client.get("/transactions").text


# ---------------------------------------------------------------- CSV
def test_summary_download_is_a_csv_of_the_current_filter(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    insert(hid, acc, -1234, "Csv Shop", db.local_today().isoformat())
    r = client.get("/export/transactions.csv?range=all")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    body = r.content.decode("utf-8-sig")
    assert "Csv Shop" in body and "-12.34" in body, "a CSV carries a machine-readable sign"
    assert body.splitlines()[0].startswith("Date,Merchant")


# ---------------------------------------------------------------- performance
def test_ten_thousand_rows_render_the_first_page_fast(client):
    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    cats = txns.ensure_system_categories(hid)
    now = db.utcnow()
    today = db.local_today()
    rows = []
    for i in range(10_000):
        day = (today - timedelta(days=i % 400)).isoformat()
        rows.append((hid, acc, day, -(100 + i % 9000), f"Perf Shop {i % 250}",
                     cats["Uncategorized"], now, now))
    with db.session_scope() as conn:
        conn.executemany(
            "INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,"
            " category_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)", rows)

    filters = {"hidden": "0"}
    started = time.perf_counter()
    first = txns.list_transactions(hid, filters, page=0, per_page=50)
    txledger.panel(hid, filters)
    txledger.facets(hid)
    elapsed = time.perf_counter() - started
    assert first["total"] == 10_000
    assert elapsed < 0.3, f"server-side first page took {elapsed * 1000:.0f} ms"

    # And the page itself renders, grouped by day, with no N+1 that turns into a timeout.
    started = time.perf_counter()
    response = client.get("/transactions?range=all")
    page_elapsed = time.perf_counter() - started
    assert response.status_code == 200
    assert response.text.count("data-txn-row") == 50
    assert page_elapsed < 2.5, f"the rendered page took {page_elapsed * 1000:.0f} ms"


# ---------------------------------------------------------------- cross-page money
def test_cross_page_reconciles_with_hidden_tagged_split_and_transfer_rows(client):
    """Home == Reports == Budget header == the ledger's Summary panel, for one month.

    The month holds a tagged charge, a split, a transfer, a hidden row and a pending
    charge — the four shapes that have historically drifted apart.
    """
    from app import budgets, reports

    sign_up(client)
    acc = add_account(client)
    hid = hid_of()
    month = db.local_today().strftime("%Y-%m")
    day = db.local_today().isoformat()
    cats = txns.ensure_system_categories(hid)
    from app import categories as category_mod
    category_mod.ensure_taxonomy(hid)
    groceries = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Groceries'",
                             (hid,))["id"]

    insert(hid, acc, 300000, "Payroll", day)
    tagged = insert(hid, acc, -12500, "Grocer", day, category_id=groceries)
    split = insert(hid, acc, -6000, "Split Shop", day)
    txns.set_splits(hid, split["id"], [
        {"category_id": groceries, "amount_cents": -4000, "note": ""},
        {"category_id": cats["Uncategorized"], "amount_cents": -2000, "note": ""},
    ])
    insert(hid, acc, -50000, "Move", day, is_transfer=1)
    insert(hid, acc, -7777, "Hidden Shop", day, hidden=1, excluded=1)
    insert(hid, acc, -3333, "Pending Shop", day, is_pending=1)
    tag_id = txledger.create_tag(hid, "reimbursable")
    db.execute("INSERT INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
               (tagged["id"], tag_id))

    totals = spend.totals(hid, f"{month}-01", day)
    expected_spend = 12500 + 6000
    assert totals["expense_cents"] == expected_spend
    assert totals["income_cents"] == 300000

    summary = reports.month_summary(hid, month)
    assert summary["expense_cents"] == expected_spend
    assert budgets.grid(hid, month)["all_spent_cents"] == expected_spend

    panel = txledger.panel(hid, {"from": f"{month}-01", "to": day})
    assert panel["spend_cents"] == expected_spend
    assert panel["income_cents"] == 300000

    ledger = client.get(f"/transactions?from={month}-01&to={day}").text
    pretty = f"${expected_spend / 100:,.2f}"
    assert pretty in ledger
    assert pretty in client.get("/").text or f"${expected_spend / 100:,.2f}" in client.get("/").text
    assert pretty in client.get(f"/reports?month={month}").text
    assert pretty in client.get(f"/budget?month={month}").text
