"""Ledger integrity (batch 1): one regression test per Zone 1 finding, Z1-01..Z1-21.

Each test builds its own rows in the throwaway database the conftest points at. The
Plaid transport is mocked, so nothing touches the network, the live DB or secret/.
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import categories, csv_import, db, plaid, plaid_sync, repair, reports, rules, txns
from app.main import app

PASSWORD = "correct horse battery staple"
MONTH = "2026-03"
START, END = "2026-03-01", "2026-03-31"

MAPPING = {"date_col": 0, "desc_col": 1, "amount_col": 2, "date_format": "%m/%d/%Y"}
CSV = "Date,Description,Amount\n03/05/2026,MERCHANT A,-25.00\n"


@pytest.fixture(autouse=True)
def clean_db(tmp_path, monkeypatch):
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    monkeypatch.setenv("PLAID_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("PLAID_SECRET", "test-secret")
    monkeypatch.setenv("PLAID_MAX_ITEMS", "10")
    monkeypatch.setenv("BANANA_ENV", "dev")
    monkeypatch.setattr(db.config, "PLAID_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(db.config, "PLAID_MAX_ITEMS", 10)
    db.migrate()
    yield


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


def sign_up(client) -> int:
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "The Banana Stand",
                                "name": "Zach", "email": "zach@example.com",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "zach@example.com",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households")["id"]


def seed(client) -> int:
    """A household with a checking account, a card and one Plaid item."""
    hid = sign_up(client)
    item_pk = db.execute(
        "INSERT INTO plaid_items(household_id, plaid_item_id, access_token_enc, created_at, updated_at)"
        " VALUES (?,?,'x',?,?)", (hid, "item-1", db.utcnow(), db.utcnow()))
    for name, typ, plaid_id in (("Checking", "checking", "pa-checking"),
                                ("Card", "credit_card", "pa-card")):
        db.execute(
            "INSERT INTO accounts(household_id, name, type, plaid_account_id, plaid_item_id,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (hid, name, typ, plaid_id, item_pk, db.utcnow(), db.utcnow()))
    txns.ensure_system_categories(hid)
    categories.ensure_taxonomy(hid)
    return hid


def acct(name="Checking") -> int:
    return db.query_one("SELECT id FROM accounts WHERE name = ?", (name,))["id"]


def cats(hid) -> dict:
    return {c["name"].lower(): c["id"] for c in categories.list_categories(hid)}


def item() -> dict:
    return dict(db.query_one("SELECT * FROM plaid_items WHERE id = 1"))


def plaid_txn(ext_id, amount, day="2026-03-05", merchant="MERCHANT A", pending=False,
              pending_id=None, pfc=None, account="pa-checking") -> dict:
    body = {"transaction_id": ext_id, "account_id": account, "amount": amount,
            "date": day, "merchant_name": merchant, "pending": pending}
    if pending_id:
        body["pending_transaction_id"] = pending_id
    if pfc:
        body["personal_finance_category"] = {"primary": pfc}
    return body


def page(added=(), modified=(), removed=(), cursor="cur-1", more=False) -> dict:
    return {"added": list(added), "modified": list(modified), "removed": list(removed),
            "next_cursor": cursor, "has_more": more}


@pytest.fixture()
def transport(monkeypatch):
    """Feed a list of pages to sync_item, one transport call per page."""
    monkeypatch.setattr(plaid, "decrypt_token", lambda value: "token")
    monkeypatch.setattr(plaid, "accounts_get", lambda token: [])
    state = {"pages": []}

    def run(pages):
        queue = iter(pages)
        monkeypatch.setattr(plaid, "transactions_sync", lambda token, cursor: next(queue))
        return plaid_sync.sync_item(1, item())

    state["run"] = run
    monkeypatch.setattr(plaid, "transactions_sync", lambda token, cursor: _never())
    return state


def _never():
    raise AssertionError("no page was queued")


def live(where="1=1", params=()) -> int:
    return db.query_one(
        f"SELECT COUNT(*) AS n FROM transactions WHERE deleted_at IS NULL AND {where}", params)["n"]


def spend(hid, positive=False) -> int:
    return sum(v["total"] for v in
               reports._flow_by_category(hid, START, END, positive=positive).values())


# ---------------------------------------------------------------- Z1-01
def test_z1_01_split_parent_never_regains_a_category(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 100.00)])])
    tid = db.query_one("SELECT id FROM transactions")["id"]
    c = cats(hid)
    txns.set_splits(hid, tid, [{"category_id": c["groceries"], "amount_cents": -6000},
                               {"category_id": c["uncategorized"], "amount_cents": -4000}])

    transport["run"]([page(modified=[plaid_txn("t1", 100.00, merchant="MERCHANT B")], cursor="c2")])

    row = db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))
    assert row["category_id"] is None, "a bank rename must not refile a split parent"
    assert spend(hid) == 10000, "the same charge must be counted once, through its lines"


def test_z1_01b_bulk_category_cannot_file_a_split_parent(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-06", -10000, "MERCHANT BULK")
    txns.set_splits(hid, tid, [{"category_id": c["groceries"], "amount_cents": -9000},
                               {"category_id": c["uncategorized"], "amount_cents": -1000}])

    assert txns.bulk(hid, [tid], "category", str(c["dining out"])) == 0
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))["category_id"] is None
    assert spend(hid) == 10000


# ---------------------------------------------------------------- Z1-02
def test_z1_02_amount_edit_refused_while_split(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -10000, "MERCHANT SPLIT")
    txns.set_splits(hid, tid, [{"category_id": c["groceries"], "amount_cents": -6000},
                               {"category_id": c["uncategorized"], "amount_cents": -4000}])

    assert txns.update_field(hid, tid, "amount_cents", -12000) is False
    parent = db.query_one("SELECT amount_cents FROM transactions WHERE id = ?", (tid,))["amount_cents"]
    split_sum = db.query_one("SELECT SUM(amount_cents) AS s FROM transaction_splits"
                             " WHERE transaction_id = ?", (tid,))["s"]
    assert parent == split_sum == -10000

    # And the form cannot even offer the change.
    page_html = client.get(f"/transactions/{tid}").text
    assert re.search(r'id="d-amount"[^>]*disabled', page_html), "amount input must be disabled with splits"

    r = client.post(f"/transactions/{tid}/update", data={
        "csrf": csrf_of(page_html), "merchant": "MERCHANT SPLIT", "posted_on": "2026-03-05",
        "amount": "-120.00", "category_id": "", "notes": "", "is_pending": "", "excluded": "",
        "is_transfer": "",
    }, follow_redirects=False)
    assert "splits=" in r.headers["location"]
    assert db.query_one("SELECT amount_cents FROM transactions WHERE id = ?", (tid,))["amount_cents"] == -10000


# ---------------------------------------------------------------- Z1-03
def test_z1_03_deleted_row_is_not_resurrected_by_modify(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 10.00)])])
    tid = db.query_one("SELECT id FROM transactions")["id"]
    txns.soft_delete(hid, tid)

    transport["run"]([page(modified=[plaid_txn("t1", 10.00, merchant="MERCHANT B")], cursor="c2")])

    row = db.query_one("SELECT deleted_at FROM transactions WHERE id = ?", (tid,))
    assert row["deleted_at"] is not None, "the user's deletion is durable"


# ---------------------------------------------------------------- Z1-04
def test_z1_04_manual_transfer_flag_survives_modify(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 50.00)])])
    tid = db.query_one("SELECT id FROM transactions")["id"]
    txns.update_field(hid, tid, "category_id", cats(hid)["transfer"])
    db.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ?", (tid,))

    transport["run"]([page(modified=[plaid_txn("t1", 50.00, merchant="B")], cursor="c2")])

    row = db.query_one("SELECT is_transfer, category_id FROM transactions WHERE id = ?", (tid,))
    assert row["is_transfer"] == 1
    assert row["category_id"] == cats(hid)["transfer"]


# ---------------------------------------------------------------- Z1-05
def test_z1_05_csv_after_feed_is_a_duplicate(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 25.00)])])
    token = csv_import.save_upload("x.csv", CSV.encode())
    preview = csv_import.build_preview(token, acct(), MAPPING)
    assert preview["account_connected"] is True
    assert preview["new_count"] == 0 and preview["duplicate_count"] == 1
    assert csv_import.commit(token, hid, acct(), MAPPING)["imported"] == 0
    assert live() == 1


def test_z1_05b_feed_adopts_a_row_the_csv_already_imported(client, transport):
    hid = seed(client)
    token = csv_import.save_upload("x.csv", CSV.encode())
    assert csv_import.commit(token, hid, acct(), MAPPING)["imported"] == 1

    transport["run"]([page(added=[plaid_txn("t1", 25.00)])])

    assert live("posted_on = '2026-03-05' AND amount_cents = -2500") == 1
    row = db.query_one("SELECT external_id FROM transactions WHERE posted_on = '2026-03-05'")
    assert row["external_id"] == "t1", "the imported row becomes the bank's row"


# ---------------------------------------------------------------- Z1-06
def test_z1_06_manual_uncategorized_stays_uncategorized(client, transport):
    hid = seed(client)
    c = cats(hid)
    transport["run"]([page(added=[plaid_txn("t1", 20.00, pfc="GENERAL_MERCHANDISE")])])
    tid = db.query_one("SELECT id FROM transactions")["id"]
    db.execute("UPDATE transactions SET category_id = ?, category_source = 'manual' WHERE id = ?",
               (c["uncategorized"], tid))

    transport["run"]([page(modified=[plaid_txn("t1", 20.00, merchant="B",
                                               pfc="GENERAL_MERCHANDISE")], cursor="c2")])

    row = db.query_one("SELECT category_id, category_source FROM transactions WHERE id = ?", (tid,))
    assert row["category_id"] == c["uncategorized"]
    assert row["category_source"] == "manual"


# ---------------------------------------------------------------- Z1-07
def test_z1_07_card_and_loan_payments_are_transfers(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[
        plaid_txn("t1", 400.00, pfc="LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
        plaid_txn("t2", 200.00, pfc="LOAN_PAYMENTS_CAR_PAYMENT"),
        plaid_txn("t3", 75.00, pfc="FOOD_AND_DRINK"),
    ])])
    rows = {r["external_id"]: r for r in db.query_all("SELECT * FROM transactions")}
    assert rows["t1"]["is_transfer"] == 1 and rows["t1"]["category_id"] == cats(hid)["transfer"]
    assert rows["t2"]["is_transfer"] == 1
    assert rows["t3"]["is_transfer"] == 0, "an ordinary purchase stays spend"


def test_z1_07b_income_pfc_on_a_liability_is_never_income(client, transport):
    seed(client)
    transport["run"]([page(added=[plaid_txn("t1", -100.00, pfc="INCOME", account="pa-card")])])
    row = db.query_one("SELECT category_id FROM transactions WHERE external_id = 't1'")
    assert row["category_id"] != cats(1)["income"]


# ---------------------------------------------------------------- Z1-08
def test_z1_08_unmapped_account_holds_the_cursor(client, transport):
    seed(client)
    summary = transport["run"]([page(added=[plaid_txn("t1", 10.00, account="pa-other")],
                                     cursor="cur-1")])
    assert summary["skipped"] == 1
    saved = db.query_one("SELECT cursor, status, last_sync_summary FROM plaid_items WHERE id = 1")
    assert saved["cursor"] is None, "the cursor must not move past rows that were not written"
    assert "skipped" in saved["last_sync_summary"]
    assert saved["status"] == "good"

    # The pages are replayed, and the mapped rows are not duplicated.
    transport["run"]([page(added=[plaid_txn("t1", 10.00, account="pa-other")], cursor="cur-1")])
    assert live() == 0


# ---------------------------------------------------------------- Z1-09
def test_z1_09_recategorising_out_of_transfer_clears_the_flag(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X", category_id=c["transfer"])
    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 1

    txns.update_field(hid, tid, "category_id", c["groceries"])

    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 0
    assert spend(hid) == 1000, "the row is back in spend"


def test_z1_09b_repair_reconciles_stale_flags_and_is_idempotent(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -754500, "X", category_id=c["groceries"])
    db.execute("UPDATE transactions SET is_transfer = 1, category_source = 'manual' WHERE id = ?", (tid,))

    dry = repair.repair_transfer_flags(hid)
    assert (dry["cleared"], dry["set"]) == (1, 0)
    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 1

    applied = repair.repair_transfer_flags(hid, apply=True)
    assert applied["cleared"] == 1
    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 0
    assert repair.repair_transfer_flags(hid, apply=True)["cleared"] == 0


# ---------------------------------------------------------------- Z1-10
def test_z1_10_pending_rows_stay_out_of_budget_and_report_math(client):
    from app import budgets

    hid = seed(client)
    c = cats(hid)
    txns.create(hid, acct(), "2026-03-03", -10000, "SHOP", category_id=c["groceries"])
    txns.create(hid, acct(), "2026-03-04", -9999, "HOLD", category_id=c["groceries"], is_pending=True)
    txns.create(hid, acct(), "2026-03-05", 500000, "PAY", category_id=c["income"])

    assert budgets.spent_in(budgets.spent_map(hid), "2026-03", c["groceries"]) == 10000
    detail = reports.month_summary(hid, MONTH)
    assert detail["expense_cents"] == 10000
    assert detail["income_cents"] == 500000
    assert spend(hid) == 10000


# ---------------------------------------------------------------- Z1-11
def test_z1_11_reimport_after_delete_restores_the_rows(client):
    hid = seed(client)
    token = csv_import.save_upload("x.csv", CSV.encode())
    assert csv_import.commit(token, hid, acct(), MAPPING)["imported"] == 1
    tid = db.query_one("SELECT id FROM transactions")["id"]
    txns.soft_delete(hid, tid)

    again = csv_import.commit(csv_import.save_upload("x.csv", CSV.encode()), hid, acct(), MAPPING)

    assert again["imported"] == 1 and again["restored"] == 1
    assert live() == 1


# ---------------------------------------------------------------- Z1-12
def test_z1_12_unambiguous_transfer_pair_is_linked(client):
    hid = seed(client)
    c = cats(hid)
    out = txns.create(hid, acct("Checking"), "2026-03-05", -50000, "MOVE", category_id=c["transfer"])
    inbound = txns.create(hid, acct("Card"), "2026-03-06", 50000, "MOVE", category_id=c["transfer"])

    assert db.query_one("SELECT transfer_peer_id FROM transactions WHERE id = ?", (out,))["transfer_peer_id"] == inbound
    assert db.query_one("SELECT transfer_peer_id FROM transactions WHERE id = ?", (inbound,))["transfer_peer_id"] == out
    assert txns.unmatched_transfers(hid) == 0
    assert repair.repair_transfer_pairs(hid, apply=True)["pairs"] == 0, "already paired, so idempotent"


def test_z1_12b_ambiguous_transfer_stays_unpaired(client):
    hid = seed(client)
    c = cats(hid)
    db.execute("INSERT INTO accounts(household_id, name, type, created_at, updated_at)"
               " VALUES (?, 'Savings', 'savings', ?, ?)", (hid, db.utcnow(), db.utcnow()))
    # Written straight to the table: `create` links a pair the moment one becomes
    # unambiguous, so the ambiguity has to exist before pairing is attempted.
    for account, cents, day in (("Checking", -50000, "2026-03-05"), ("Card", 50000, "2026-03-06"),
                                ("Savings", 50000, "2026-03-06")):
        db.execute(
            "INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,"
            " category_id, is_transfer, created_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?)",
            (hid, acct(account), day, cents, "MOVE", c["transfer"], db.utcnow(), db.utcnow()))

    assert txns.unmatched_transfers(hid) == 3, "two candidates is a guess, so no pair"
    assert repair.repair_transfer_pairs(hid, apply=True)["pairs"] == 0


# ---------------------------------------------------------------- Z1-13
def test_z1_13_bulk_edit_is_reachable_and_guarded(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 25.00), plaid_txn("t2", 30.00)])])
    html = client.get("/transactions").text
    assert 'name="ids"' in html, "the ledger must render row checkboxes"
    assert 'action="/transactions/bulk"' in html

    ids = [r["id"] for r in db.query_all("SELECT id FROM transactions")]
    r = client.post("/transactions/bulk", data={
        "csrf": csrf_of(html), "ids": [str(i) for i in ids], "op": "category",
        "value": str(cats(hid)["groceries"]), "next": "/transactions",
    }, follow_redirects=False)
    assert "bulk=2" in r.headers["location"]
    assert db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE category_source = 'manual'")["n"] == 2


# ---------------------------------------------------------------- Z1-14
def test_z1_14_apply_to_uncategorized_is_honoured_on_one_row(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "MERCHANT A")
    rules.create_rule(hid, "r", [{"field": "merchant", "op": "contains", "value": "merchant a"}],
                      "category", str(c["groceries"]), apply_to="uncategorized")
    db.execute("UPDATE transactions SET category_id = ?, category_source = 'import' WHERE id = ?",
               (c["income"], tid))

    assert rules.apply_to_transaction(hid, tid) is None
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))["category_id"] == c["income"]


def test_z1_14b_rule_never_files_a_split_parent(client):
    hid = seed(client)
    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "MERCHANT A")
    txns.set_splits(hid, tid, [{"category_id": c["groceries"], "amount_cents": -600},
                               {"category_id": c["uncategorized"], "amount_cents": -400}])
    rules.create_rule(hid, "r", [{"field": "merchant", "op": "contains", "value": "merchant a"}],
                      "category", str(c["dining out"]), apply_to="all")

    assert rules.apply_to_transaction(hid, tid) is None
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))["category_id"] is None


# ---------------------------------------------------------------- Z1-15
def test_z1_15_replayed_add_is_counted_as_modified(client, transport):
    seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 10.00)])])
    again = transport["run"]([page(added=[plaid_txn("t1", 10.00)], cursor="cur-2")])
    assert (again["added"], again["modified"]) == (0, 1)
    assert live() == 1


# ---------------------------------------------------------------- Z1-16
def test_z1_16_bulk_reports_rows_changed_not_ids_posted(client):
    hid = seed(client)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X")
    txns.soft_delete(hid, tid)

    assert txns.bulk(hid, [tid], "delete") == 0
    assert txns.bulk(hid, [tid], "restore") == 1
    assert txns.bulk(hid, [tid, 999999], "exclude") == 1


# ---------------------------------------------------------------- Z1-17
def test_z1_17_non_plaid_failure_marks_the_item(client, monkeypatch):
    seed(client)
    monkeypatch.setattr(plaid, "decrypt_token", lambda value: "token")

    def boom(token, cursor):
        raise ValueError("bad payload")

    monkeypatch.setattr(plaid, "transactions_sync", boom)
    summary = plaid_sync.sync_item(1, item())

    saved = db.query_one("SELECT status, error_code FROM plaid_items WHERE id = 1")
    assert saved["status"] == "error"
    assert saved["error_code"] == "ValueError"
    assert summary["error"] == "ValueError", "the caller gets a summary, not an exception"


# ---------------------------------------------------------------- Z1-18
def test_z1_18_retyping_a_category_reconciles_the_flag(client):
    hid = seed(client)
    c = cats(hid)
    own = categories.create(hid, "Moves", kind="transfer")
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X", category_id=own)

    categories.update(hid, own, kind="expense")

    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 0
    assert categories.get_category(hid, own)["kind"] == "expense"
    assert c["groceries"]


def test_z1_18b_category_cannot_be_its_own_ancestor(client):
    hid = seed(client)
    parent = categories.create(hid, "Parent")
    child = categories.create(hid, "Child", parent_id=parent)

    with pytest.raises(ValueError):
        categories.update(hid, parent, parent_id=child)
    with pytest.raises(ValueError):
        categories.update(hid, parent, parent_id=parent)


def test_z1_18c_merge_reconciles_the_flag(client):
    hid = seed(client)
    source = categories.create(hid, "Card payments", kind="transfer")
    target = categories.create(hid, "Fees", kind="expense")
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X", category_id=source)

    categories.merge(hid, source, target)

    assert db.query_one("SELECT is_transfer FROM transactions WHERE id = ?", (tid,))["is_transfer"] == 0


# ---------------------------------------------------------------- Z1-19
def test_z1_19_clearing_a_category_is_recorded_as_manual(client, transport):
    hid = seed(client)
    transport["run"]([page(added=[plaid_txn("t1", 20.00)])])
    tid = db.query_one("SELECT id FROM transactions")["id"]
    db.execute("UPDATE transactions SET category_id = ?, category_source = 'rule' WHERE id = ?",
               (cats(hid)["groceries"], tid))
    html = client.get(f"/transactions/{tid}").text

    client.post(f"/transactions/{tid}/update", data={
        "csrf": csrf_of(html), "merchant": "MERCHANT A", "posted_on": "2026-03-05",
        "amount": "-20.00", "category_id": "", "notes": "", "is_pending": "", "excluded": "",
        "is_transfer": "",
    }, follow_redirects=False)

    row = db.query_one("SELECT category_id, category_source FROM transactions WHERE id = ?", (tid,))
    assert row["category_id"] is None
    assert row["category_source"] == "manual", "a deliberate clear must not be refilled by the next sync"


# ---------------------------------------------------------------- Z1-20
def test_z1_20_refund_nets_against_its_category_not_income(client):
    hid = seed(client)
    c = cats(hid)
    txns.create(hid, acct(), "2026-03-03", -10000, "SHOP", category_id=c["groceries"])
    txns.create(hid, acct(), "2026-03-09", 2500, "SHOP REFUND", category_id=c["groceries"])
    txns.create(hid, acct(), "2026-03-05", 500000, "PAY", category_id=c["income"])

    summary = reports.month_summary(hid, MONTH)
    assert summary["income_cents"] == 500000, "a refund is not income"
    assert summary["expense_cents"] == 7500, "the refund reduces the spend it came from"
    assert spend(hid) == 7500
    assert spend(hid, positive=True) == 500000


# ---------------------------------------------------------------- Z1-21
def test_z1_21_another_households_category_is_rejected(client):
    hid = seed(client)
    other = db.execute("INSERT INTO households(name, created_at) VALUES ('Other', ?)", (db.utcnow(),))
    foreign = categories.create(other, "Foreign")

    c = cats(hid)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X")
    with pytest.raises(txns.SplitError):
        txns.set_splits(hid, tid, [{"category_id": foreign, "amount_cents": -600},
                                   {"category_id": c["groceries"], "amount_cents": -400}])
    assert txns.update_field(hid, tid, "category_id", foreign) is False
    assert txns.bulk(hid, [tid], "category", str(foreign)) == 0
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))["category_id"] != foreign

    rules.create_rule(hid, "bad", [{"field": "merchant", "op": "contains", "value": "x"}],
                      "category", str(foreign), apply_to="all")
    rules.apply_to_transaction(hid, tid)
    assert db.query_one("SELECT category_id FROM transactions WHERE id = ?", (tid,))["category_id"] != foreign


# ---------------------------------------------------------------- schema
def test_ledger_integrity_migration_applied(client):
    versions = {r["version"] for r in db.query_all("SELECT version FROM schema_migrations")}
    # One chain now: the server tree's numbering is canonical (the desktop's 019 is an
    # alias recognised by db.LEGACY_MIGRATIONS).
    assert "018_ledger_integrity" in versions
    indexes = {r["name"] for r in db.query_all(
        "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_txn_transfer_pair", "idx_txn_account_date_amount"} <= indexes


def test_zero_amount_edit_is_refused(client):
    hid = seed(client)
    tid = txns.create(hid, acct(), "2026-03-05", -1000, "X")
    assert txns.update_field(hid, tid, "amount_cents", 0) is False
    assert db.query_one("SELECT amount_cents FROM transactions WHERE id = ?", (tid,))["amount_cents"] == -1000
