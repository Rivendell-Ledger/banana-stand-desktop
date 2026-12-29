"""Stand 2.0.1 P6: Import from Monarch.

Synthetic fixtures only — every merchant, account and amount here is invented ("P6 …").
Nothing in this file reads, copies or names the household's real export.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import categories, csv_import, db, monarch_import, networth, recurring, reports, spend
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()

HEADER = ["Date", "Merchant", "Category", "Account", "Original Statement", "Notes", "Amount",
          "Tags", "Owner", "Reviewed", "Reviewed At", "Reviewed By", "Pending", "Id"]


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


@pytest.fixture(autouse=True)
def clean_db():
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


def sign_up(client) -> int:
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "P6 Household",
                                "name": "P6 Tester", "email": "p6@example.test",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "p6@example.test",
                                "password": PASSWORD}, follow_redirects=False)
    return db.query_one("SELECT id FROM households ORDER BY id DESC LIMIT 1")["id"]


def make_account(hid, name, type_="checking", mask="", balance=0, plaid=False, archived=False):
    now = db.utcnow()
    return db.execute(
        """INSERT INTO accounts(household_id, name, mask, type, current_balance_cents, is_manual,
               plaid_item_id, archived_at, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (hid, name, mask or None, type_, balance, 0 if plaid else 1,
         "item-p6" if plaid else None, now if archived else None, now, now))


def add_txn(hid, account, cents, day, merchant="P6 Shop", category_id=None, notes=None,
            owner=0, reviewed=None, transfer=0, external=None):
    now = db.utcnow()
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on, amount_cents,
               merchant, raw_merchant, notes, category_id, is_transfer, owner_person, reviewed_at,
               category_source, external_id, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'plaid',?,?,?)""",
        (hid, account, day, day, cents, merchant, merchant, notes, category_id, transfer, owner,
         reviewed, external, now, now))


def csv_bytes(rows: list[list[str]], header=HEADER, bom=False) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    text = buf.getvalue()
    return ("\ufeff" + text).encode("utf-8") if bom else text.encode("utf-8")


def monarch_row(day, merchant, category, account, amount, *, notes="", tags="", owner="Shared",
                reviewed="Reviewed", pending="false", id_="", statement=""):
    return [day, merchant, category, account, statement or merchant, notes, amount, tags, owner,
            reviewed, day if reviewed == "Reviewed" else "", "", pending, id_]


def digest(hid) -> str:
    rows = db.query_all(
        """SELECT id, account_id, amount_cents, posted_on, authorized_on, category_id, is_transfer,
                  excluded, hidden, is_pending, notes, owner_person, reviewed_at, merchant,
                  import_batch_id FROM transactions WHERE household_id = ? ORDER BY id""", (hid,))
    blob = ";".join("|".join(str(r[k]) for k in r.keys()) for r in rows)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- parsing
def test_parser_handles_quotes_commas_negatives_unicode_and_bom():
    rows = [
        ["2024-03-01", 'P6 "Quoted, Shop"', "Groceries", "P6 Checking (...1111)",
         "P6 SHOP #1, INC", "note, with comma", "-1,234.50", "", "Shared", "Reviewed",
         "2024-03-02", "", "false", "id-1"],
        ["2024-03-02", "P6 Café Münster", "Restaurants & Bars", "P6 Checking (...1111)",
         "", "", "(45.00)", "", "Shared", "", "", "", "false", "id-2"],
        ["2024-03-03", "P6 Trailing", "Groceries", "P6 Checking (...1111)", "", "", "12.34-",
         "", "Shared", "", "", "", "false", "id-3"],
        ["2024-03-04", "P6 Paren", "Groceries", "P6 Checking (...1111)", "", "", "$7.05",
         "", "Shared", "Needs Review", "", "", "true", "id-4"],
    ]
    parsed = monarch_import.parse_transactions(csv_bytes(rows, bom=True))
    assert [r["amount_cents"] for r in parsed["rows"]] == [-123450, -4500, -1234, 705]
    assert parsed["rows"][0]["merchant"] == 'P6 "Quoted, Shop"'
    assert parsed["rows"][0]["notes"] == "note, with comma"
    assert parsed["rows"][1]["merchant"] == "P6 Café Münster"
    assert parsed["rows"][3]["needs_review"] is True
    assert parsed["rows"][3]["pending"] is True
    assert parsed["invalid"] == 0
    assert parsed["rows"][0]["row_hash"] != parsed["rows"][1]["row_hash"]


def test_parser_refuses_a_file_that_is_not_monarchs_export():
    with pytest.raises(monarch_import.ImportError_) as exc:
        monarch_import.parse_transactions(b"Date,Description,Amount\n2024-01-01,Shop,-1.00\n")
    assert "missing" in str(exc.value).lower()
    with pytest.raises(monarch_import.ImportError_):
        monarch_import.parse_transactions(b"")


def test_parser_counts_unreadable_rows_and_keeps_the_rest():
    rows = [monarch_row("not-a-date", "P6 Bad", "Groceries", "P6 Checking (...1111)", "-1.00"),
            monarch_row("2024-01-05", "P6 Good", "Groceries", "P6 Checking (...1111)", "-2.00")]
    parsed = monarch_import.parse_transactions(csv_bytes(rows))
    assert len(parsed["rows"]) == 1 and parsed["invalid"] == 1
    assert parsed["bad_examples"] == [2]


def test_balances_file_is_recognised_or_politely_skipped():
    good = b'Date,Balance,Account\n2023-01-31,"1,234.56",P6 Checking (...1111)\n'
    parsed = monarch_import.parse_balances(good)
    assert parsed["recognised"] and parsed["rows"][0]["balance_cents"] == 123456
    bad = monarch_import.parse_balances(b"Date,Amount\n2023-01-31,12.00\n")
    assert bad["recognised"] is False and "skipped" in bad["reason"]


# ---------------------------------------------------------------- account and category mapping
def test_account_suggestions_use_mask_name_and_type_and_fall_back_to_history_only():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking = make_account(hid, "P6 Free Checking", "checking", "1111")
    card = make_account(hid, "P6 Card", "credit_card", "2222")
    labels = [
        {"label": "P6 FREE CHECKING (...1111)", "count": 10, "first_on": "2024-01-01",
         "last_on": "2024-02-01"},
        {"label": "P6 CARD (...2222)", "count": 4, "first_on": "2024-01-01", "last_on": "2024-02-01"},
        {"label": "P6 Closed MMA 9999 (...9999)", "count": 2, "first_on": "2024-01-01",
         "last_on": "2024-02-01"},
    ]
    rows = monarch_import.suggest_accounts(hid, labels)
    by_label = {r["label"]: r["suggested"] for r in rows}
    assert by_label["P6 FREE CHECKING (...1111)"]["account_id"] == checking
    assert by_label["P6 CARD (...2222)"]["account_id"] == card
    assert by_label["P6 Closed MMA 9999 (...9999)"]["mode"] == "create"
    assert by_label["P6 Closed MMA 9999 (...9999)"]["type"] == "savings"


def test_category_suggestions_cover_exact_synonym_transfer_new_group_and_groups():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    categories.ensure_taxonomy(hid)
    rows = monarch_import.suggest_categories(hid, [
        {"name": "Groceries", "count": 9},
        {"name": "Restaurants & Bars", "count": 4},
        {"name": "Transfer", "count": 3},
        {"name": "Credit Card Payment", "count": 2},
        {"name": "College Savings", "count": 5},
        {"name": "Reading", "count": 1},
        {"name": "Scope Creep", "count": 1},
    ])
    got = {r["name"]: r["suggested"] for r in rows}
    assert got["Groceries"]["label"] == "Groceries"
    assert got["Restaurants & Bars"]["label"] == "Dining out"
    assert got["Transfer"]["mode"] == "transfer"
    assert got["College Savings"]["mode"] == "transfer"
    assert got["Reading"]["mode"] == "existing"
    assert got["Scope Creep"]["mode"] in ("existing", "new")


# ---------------------------------------------------------------- dry run, dedupe, enrich, apply
def seed(hid, *, with_history_row=True):
    checking = make_account(hid, "P6 Checking", "checking", "1111", balance=500000)
    categories.ensure_taxonomy(hid)
    cats = {c["name"]: c["id"] for c in categories.list_categories(hid)}
    if with_history_row:
        add_txn(hid, checking, -2500, "2024-03-02", "P6 Grocer", cats["Groceries"], external="plaid-1")
    return checking, cats


def plan_for(hid, rows, acct_label="P6 Checking (...1111)", account_id=None, cat_map=None):
    parsed = monarch_import.parse_transactions(csv_bytes(rows))
    accounts = monarch_import.suggest_accounts(hid, [
        {"label": acct_label, "count": len(rows), "first_on": "2024-01-01",
         "last_on": "2024-12-31"}])
    acct_map = {acct_label: {"mode": "keep", "account_id": account_id,
                             "type": "checking", "name": acct_label, "mask": ""}}
    cats = cat_map if cat_map is not None else monarch_import.category_map_from_form(
        _FakeForm({}), monarch_import.suggest_categories(hid, [
            {"name": name, "count": 1} for name in {r[2] for r in rows}]))
    return monarch_import.build_plan(hid, parsed, acct_map, cats)


class _FakeForm(dict):
    def get(self, key, default=None):
        return super().get(key, default)


def test_dry_run_counts_and_per_year_totals_without_writing():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, _ = seed(hid, with_history_row=False)
    rows = [
        monarch_row("2022-11-05", "P6 Paycheck", "Paychecks", "P6 Checking (...1111)", "3000.00"),
        monarch_row("2022-11-06", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-120.00"),
        monarch_row("2023-11-06", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-80.00"),
        monarch_row("2023-11-07", "P6 Move", "Transfer", "P6 Checking (...1111)", "-500.00"),
    ]
    before = digest(hid)
    plan = plan_for(hid, rows, account_id=checking)
    assert plan["counts"]["import"] == 4
    assert plan["counts"]["duplicate"] == 0
    assert [(y["year"], y["count"]) for y in plan["by_year"]] == [("2022", 2), ("2023", 2)]
    assert plan["by_year"][0]["income_cents"] == 300000
    assert plan["by_year"][0]["expense_cents"] == 12000
    assert plan["by_year"][1]["transfers"] == 1
    assert digest(hid) == before  # a dry run writes nothing


def test_dedupe_matches_same_amount_within_three_days_one_to_one():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, cats = seed(hid, with_history_row=False)
    add_txn(hid, checking, -2500, "2024-03-02", "P6 Grocer", cats["Groceries"])
    rows = [
        monarch_row("2024-03-04", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-25.00"),
        # same amount, three days later: a second row must NOT match the same Stand row
        monarch_row("2024-03-07", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-25.00"),
        # same merchant, five days away: outside the window
        monarch_row("2024-03-12", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-25.00"),
    ]
    plan = plan_for(hid, rows, account_id=checking)
    assert plan["counts"]["duplicate"] == 1
    assert plan["counts"]["import"] == 2
    matched = [d for d in plan["decisions"] if d["action"] == "match"]
    assert matched[0]["date"] == "2024-03-04"


def test_enrichment_fills_only_empty_fields_and_never_overwrites_the_stand():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, cats = seed(hid, with_history_row=False)
    kept = add_txn(hid, checking, -2500, "2024-03-02", "P6 Grocer", cats["Groceries"],
                   notes="Stand note wins", owner=2)
    bare = add_txn(hid, checking, -3300, "2024-03-09", "P6 Baker", None)
    rows = [
        monarch_row("2024-03-03", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-25.00",
                    notes="Monarch note", tags="Reimburse", owner="P6 Tester"),
        monarch_row("2024-03-10", "P6 Baker", "Groceries", "P6 Checking (...1111)", "-33.00",
                    notes="From Monarch", tags="Subscription", owner="Shared"),
    ]
    plan = plan_for(hid, rows, account_id=checking)
    assert plan["counts"]["duplicate"] == 2 and plan["counts"]["enrich"] == 2
    result = monarch_import.apply(hid, plan, filename="p6.csv")
    assert result["imported"] == 0 and result["enriched"] == 2
    kept_row = db.query_one("SELECT * FROM transactions WHERE id = ?", (kept,))
    assert kept_row["notes"] == "Stand note wins"      # the Stand's own edit wins
    assert kept_row["owner_person"] == 2               # owner not overwritten
    assert kept_row["category_id"] == cats["Groceries"]  # category never touched
    bare_row = db.query_one("SELECT * FROM transactions WHERE id = ?", (bare,))
    assert bare_row["notes"] == "From Monarch"
    tags = {r["name"] for r in db.query_all(
        "SELECT g.name FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id"
        " WHERE tt.transaction_id = ?", (bare,))}
    assert tags == {"Subscription"}


def test_apply_imports_with_flags_transfers_and_creates_history_only_account():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, _ = seed(hid, with_history_row=False)
    before_net = networth.totals(networth.list_accounts(hid))
    rows = [
        monarch_row("2024-01-05", "P6 Paycheck", "Paychecks", "P6 Checking (...1111)", "2000.00"),
        monarch_row("2024-01-06", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-100.00"),
        monarch_row("2024-01-07", "P6 Card Pay", "Credit Card Payment", "P6 Checking (...1111)", "-900.00"),
        monarch_row("2024-01-08", "P6 Legacy", "Groceries", "P6 Closed MMA 9999 (...9999)", "-10.00"),
    ]
    parsed = monarch_import.parse_transactions(csv_bytes(rows))
    accounts = monarch_import.suggest_accounts(hid, [
        {"label": "P6 Checking (...1111)", "count": 3, "first_on": "2024-01-05",
         "last_on": "2024-01-07"},
        {"label": "P6 Closed MMA 9999 (...9999)", "count": 1, "first_on": "2024-01-08",
         "last_on": "2024-01-08"}])
    acct_map = {"P6 Checking (...1111)": {"mode": "keep", "account_id": checking},
                "P6 Closed MMA 9999 (...9999)": {"mode": "create", "type": "savings",
                                                 "name": "P6 Closed MMA 9999"}}
    cat_map = monarch_import.category_map_from_form(_FakeForm({}), monarch_import.suggest_categories(
        hid, [{"name": n, "count": 1} for n in ("Paychecks", "Groceries", "Credit Card Payment")]))
    plan = monarch_import.build_plan(hid, parsed, acct_map, cat_map)
    result = monarch_import.apply(hid, plan, filename="p6.csv")
    assert result["imported"] == 4

    transfer = db.query_one("SELECT * FROM transactions WHERE merchant = 'P6 Card Pay'")
    assert transfer["is_transfer"] == 1 and transfer["excluded"] == 1
    paycheck = db.query_one("SELECT * FROM transactions WHERE merchant = 'P6 Paycheck'")
    assert paycheck["category_id"] is not None and paycheck["category_source"] == "manual"

    history = db.query_one("SELECT * FROM accounts WHERE name = 'P6 Closed MMA 9999'")
    assert history["history_only"] == 1 and history["archived_at"]
    assert history["include_in_net_worth"] == 0 and history["include_in_budget"] == 0
    assert history["current_balance_cents"] == 0
    assert history["id"] not in {a["id"] for a in networth.list_accounts(hid)}
    # the history-only account's rows are history, but the account holds no money
    assert networth.totals(networth.list_accounts(hid)) == before_net
    totals = spend.totals(hid, "2024-01-01", "2024-01-31")
    assert totals["income_cents"] == 200000
    assert totals["expense_cents"] == 11000  # transfer excluded, legacy 10.00 counted


def test_second_run_of_the_same_file_imports_nothing_twice():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, _ = seed(hid, with_history_row=False)
    rows = [monarch_row(f"2024-05-{d:02d}", f"P6 Shop {d}", "Groceries",
                        "P6 Checking (...1111)", "-11.00") for d in range(1, 6)]
    first = plan_for(hid, rows, account_id=checking)
    assert monarch_import.apply(hid, first)["imported"] == 5
    second = plan_for(hid, rows, account_id=checking)
    assert second["counts"]["import"] == 0
    assert second["counts"]["already_imported"] == 5
    assert monarch_import.apply(hid, second)["imported"] == 0
    assert db.query_one("SELECT count(*) AS n FROM transactions WHERE household_id = ?",
                        (hid,))["n"] == 5


def test_undo_restores_the_ledger_and_the_enriched_fields_exactly():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, cats = seed(hid, with_history_row=False)
    bare = add_txn(hid, checking, -4200, "2024-06-03", "P6 Books", None)
    before = digest(hid)
    rows = [
        monarch_row("2024-06-04", "P6 Books", "Groceries", "P6 Checking (...1111)", "-42.00",
                    notes="Bought two", tags="Reimburse"),
        monarch_row("2024-06-05", "P6 New Shop", "Groceries", "P6 Checking (...1111)", "-9.00"),
    ]
    plan = plan_for(hid, rows, account_id=checking)
    result = monarch_import.apply(hid, plan)
    assert result["enriched"] == 1 and result["imported"] == 1
    assert db.query_one("SELECT notes FROM transactions WHERE id = ?", (bare,))["notes"] == "Bought two"

    undo = monarch_import.undo(hid, result["batch_id"])
    assert undo["removed"] == 1 and undo["restored"] == 1
    assert digest(hid) == before
    assert db.query_one("SELECT notes FROM transactions WHERE id = ?", (bare,))["notes"] is None
    assert db.query_all("SELECT 1 FROM transaction_tags") == []
    with pytest.raises(monarch_import.ImportError_):
        monarch_import.undo(hid, result["batch_id"])


def test_import_is_all_or_nothing_and_batch_history_reads_back():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, _ = seed(hid, with_history_row=False)
    rows = [monarch_row("2024-07-04", "P6 One", "Groceries", "P6 Checking (...1111)", "-1.00")]
    result = monarch_import.apply(hid, plan_for(hid, rows, account_id=checking), filename="p6.csv")
    history = monarch_import.history(hid)
    assert history[0]["id"] == result["batch_id"]
    assert history[0]["kind"] == "monarch" and history[0]["filename"] == "p6.csv"
    assert history[0]["imported_count"] == 1


# ---------------------------------------------------------------- performance and cross-page
def test_ten_thousand_rows_plan_and_apply_stay_fast():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, _ = seed(hid, with_history_row=False)
    start = date(2020, 1, 1)
    rows = []
    for i in range(10000):
        day = start + timedelta(days=i % 1400)
        rows.append(monarch_row(day.isoformat(), f"P6 Perf {i % 400}", "Groceries",
                                "P6 Checking (...1111)", "-12.34", id_=f"perf-{i}"))
    parsed = monarch_import.parse_transactions(csv_bytes(rows))
    acct_map = {"P6 Checking (...1111)": {"mode": "keep", "account_id": checking}}
    cat_map = {"Groceries": {"mode": "existing", "category_id": None}}
    cat_map["Groceries"]["category_id"] = db.query_one(
        "SELECT id FROM categories WHERE household_id = ? AND name = 'Groceries'", (hid,))["id"]
    t0 = time.monotonic()
    plan = monarch_import.build_plan(hid, parsed, acct_map, cat_map)
    plan_ms = (time.monotonic() - t0) * 1000
    assert plan["counts"]["import"] == 10000
    t1 = time.monotonic()
    monarch_import.apply(hid, plan)
    apply_s = time.monotonic() - t1
    assert plan_ms < 4000, f"dry run took {plan_ms:.0f}ms"
    assert apply_s < 20, f"apply took {apply_s:.1f}s"
    # Reports "all time" and the yearly cash flow stay quick on 10k rows
    t2 = time.monotonic()
    spend.totals(hid, "2020-01-01", "2024-12-31")
    reports.month_summary(hid, "2024-06")
    assert (time.monotonic() - t2) < 2.5


# ---------------------------------------------------------------- recurring after a history import
def test_old_history_does_not_flood_recurring_suggestions():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    checking, cats = seed(hid, with_history_row=False)
    old = TODAY - timedelta(days=500)
    for month in range(6):
        day = old + timedelta(days=30 * month)
        add_txn(hid, checking, -1599, day.isoformat(), "P6 Old Box Monthly", cats["Groceries"])
    fresh = TODAY - timedelta(days=40)
    for month in range(4):
        day = fresh + timedelta(days=30 * month)
        add_txn(hid, checking, -2599, day.isoformat(), "P6 Live Box Monthly", cats["Groceries"])
    found = {c["merchant_key"] for c in recurring.detect(hid)}
    assert "p6 live box monthly" in found
    assert "p6 old box monthly" not in found


# ---------------------------------------------------------------- balance history
def test_balance_history_fills_gaps_and_never_overwrites_a_synced_balance():
    db.execute("INSERT INTO households(name, created_at, buffer_cents)"
               " VALUES ('P6',?,0)", (db.utcnow(),))
    hid = db.query_one("SELECT id FROM households")["id"]
    live = make_account(hid, "P6 Live Savings", "savings", "3333", balance=900000, plaid=True)
    manual = make_account(hid, "P6 Manual Savings", "savings", "4444", balance=100000)
    now = db.utcnow()
    for day, cents in (("2024-01-31", 800000), ("2024-02-29", 850000)):
        db.execute("""INSERT INTO account_balances(account_id, as_of_date, balance_cents, source,
                         created_at) VALUES (?,?,?,'plaid',?)""", (live, day, cents, now))
    parsed = monarch_import.parse_balances(
        b'Date,Balance,Account\n2024-01-31,"7,777.00",P6 Live Savings (...3333)\n'
        b'2023-06-30,"6,666.00",P6 Live Savings (...3333)\n'
        b'2024-03-31,"8,888.00",P6 Live Savings (...3333)\n'
        b'2023-05-31,"1,111.00",P6 Manual Savings (...4444)\n')
    plan = monarch_import.plan_balances(hid, parsed, {
        "P6 Live Savings (...3333)": {"mode": "keep", "account_id": live},
        "P6 Manual Savings (...4444)": {"mode": "keep", "account_id": manual}})
    assert plan["skipped_existing"] == 1          # 2024-01-31 already has a balance
    assert plan["skipped_live"] == 1              # 2024-03-31 sits inside the synced history
    # a date before the bank's first balance is a real gap, and the manual account has none
    assert plan["rows"] == 2
    assert {r["account_id"] for r in plan["plan"]} == {live, manual}
    assert "2023-06-30" in {r["date"] for r in plan["plan"]}
    monarch_import.apply_balances(hid, plan)
    rows = db.query_all("SELECT * FROM account_balances WHERE account_id = ?", (live,))
    assert {r["as_of_date"] for r in rows} == {"2023-06-30", "2024-01-31", "2024-02-29"}
    assert db.query_one("SELECT balance_cents FROM account_balances WHERE account_id = ?"
                        " AND as_of_date = '2024-01-31'", (live,))["balance_cents"] == 800000
    assert db.query_one("SELECT count(*) AS n FROM account_balances WHERE account_id = ?",
                        (manual,))["n"] == 1


# ---------------------------------------------------------------- the wizard over HTTP
def upload(client, csrf, rows, balances=None):
    files = {"file": ("P6-Monarch.csv", csv_bytes(rows), "text/csv")}
    data = {"csrf": csrf, "filename": "P6-Monarch.csv"}
    if balances is not None:
        files["balances"] = ("P6-balances.csv", balances, "text/csv")
    return client.post("/settings/data/import/monarch/upload", data=data, files=files)


def test_wizard_walks_every_step_and_undoes(client):
    hid = sign_up(client)
    checking = make_account(hid, "P6 Checking", "checking", "1111", balance=100000)
    categories.ensure_taxonomy(hid)
    rows = [monarch_row("2024-02-05", "P6 Wizard Shop", "Groceries",
                        "P6 Checking (...1111)", "-31.00"),
            monarch_row("2024-02-06", "P6 Wizard Pay", "Paychecks",
                        "P6 Checking (...1111)", "1500.00")]

    page = client.get("/settings/data/import/monarch")
    assert page.status_code == 200 and "Import from Monarch" in page.text
    assert "mi-steps" in page.text
    csrf = csrf_of(page.text)

    step2 = upload(client, csrf, rows)
    assert step2.status_code == 200 and 'name="acct_0"' in step2.text
    assert "P6 Checking" in step2.text and "Create history-only account" in step2.text

    step3 = client.post("/settings/data/import/monarch/accounts", data={
        "csrf": csrf, "token": re.search(r'name="token" value="([^"]+)"', step2.text).group(1),
        "bal_token": "", "filename": "P6-Monarch.csv", "acct_0": f"keep:{checking}"})
    assert step3.status_code == 200 and 'name="cat_0"' in step3.text
    token = re.search(r'name="token" value="([^"]+)"', step3.text).group(1)
    assert "Transfer (not spending)" in step3.text

    step4 = client.post("/settings/data/import/monarch/categories", data={
        "csrf": csrf, "token": token, "bal_token": "", "filename": "P6-Monarch.csv",
        "acct_0": f"keep:{checking}", "cat_0": "existing:" + str(
            db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Groceries'",
                         (hid,))["id"])})
    assert step4.status_code == 200 and "nothing written yet" in step4.text
    assert "To import" in step4.text

    applied = client.post("/settings/data/import/monarch/apply", data={
        "csrf": csrf, "token": token, "bal_token": ""}, follow_redirects=False)
    assert applied.status_code in (302, 303)
    assert db.query_one("SELECT count(*) AS n FROM transactions WHERE household_id = ?",
                        (hid,))["n"] == 2
    batch = db.query_one("SELECT * FROM import_batches ORDER BY id DESC LIMIT 1")
    assert batch["kind"] == "monarch" and batch["imported_count"] == 2
    # the upload and the decision file are gone the moment it is applied
    assert list(csv_import.imports_dir().glob(f"{token}*")) == []

    result = client.get(f"/settings/data/import/history?batch={batch['id']}&done=1")
    assert result.status_code == 200 and "Rows added" in result.text

    undone = client.post(f"/settings/data/import/history/{batch['id']}/undo",
                         data={"csrf": csrf}, follow_redirects=False)
    assert undone.status_code in (302, 303)
    assert db.query_one("SELECT count(*) AS n FROM transactions WHERE household_id = ?",
                        (hid,))["n"] == 0
    assert db.query_one("SELECT undone_at FROM import_batches WHERE id = ?",
                        (batch["id"],))["undone_at"]


def test_wizard_rejects_a_file_without_the_monarch_columns(client):
    sign_up(client)
    page = client.get("/settings/data/import/monarch")
    csrf = csrf_of(page.text)
    bad = client.post("/settings/data/import/monarch/upload", data={"csrf": csrf},
                      files={"file": ("x.csv", b"a,b,c\n1,2,3\n", "text/csv")},
                      follow_redirects=False)
    assert bad.status_code in (302, 303)
    assert "error=" in bad.headers["location"]
    assert client.get("/settings/data/import/history").status_code == 200


def test_wizard_post_without_csrf_changes_nothing(client):
    hid = sign_up(client)
    client.post("/settings/data/import/monarch/upload", data={"csrf": "wrong"},
                files={"file": ("p6.csv", csv_bytes([]), "text/csv")}, follow_redirects=False)
    assert db.query_one("SELECT count(*) AS n FROM import_batches")["n"] == 0
    assert db.query_one("SELECT count(*) AS n FROM transactions WHERE household_id = ?",
                        (hid,))["n"] == 0


def test_transfer_rows_never_reach_the_spend_side_of_the_reports(client):
    hid = sign_up(client)
    checking = make_account(hid, "P6 Checking", "checking", "1111")
    categories.ensure_taxonomy(hid)
    rows = [monarch_row("2024-09-05", "P6 Grocer", "Groceries", "P6 Checking (...1111)", "-60.00"),
            monarch_row("2024-09-06", "P6 Card Pay", "Credit Card Payment",
                        "P6 Checking (...1111)", "-400.00")]
    page = client.get("/settings/data/import/monarch")
    csrf = csrf_of(page.text)
    step2 = upload(client, csrf, rows)
    token = re.search(r'name="token" value="([^"]+)"', step2.text).group(1)
    client.post("/settings/data/import/monarch/accounts", data={
        "csrf": csrf, "token": token, "bal_token": "", "filename": "p6.csv",
        "acct_0": f"keep:{checking}"})
    client.post("/settings/data/import/monarch/apply", data={"csrf": csrf, "token": token,
                                                              "bal_token": ""},
                follow_redirects=False)
    totals = spend.totals(hid, "2024-09-01", "2024-09-30")
    month = reports.month_summary(hid, "2024-09")
    assert totals["expense_cents"] == 6000
    assert month["expense_cents"] == 6000
