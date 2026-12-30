"""P0 data truth: the effective date, liability signs, account identity, category groups.

Four things under test, each with the failure it prevents:

* **Effective date.** Plaid's ``date`` is the posted date; the household recognises a
  charge on its authorised date. A charge authorised on the last day of a month and
  posted on the second of the next one belongs to the first month, on *every* surface.
* **Liability signs.** A payment on a loan or mortgage reduces the debt, so it is a
  positive amount on that account; interest and fees stay negative.
* **Account identity.** One display name per account (the bank's name stays as the
  subtitle), an owner that can be ``Shared``, and one ``account_label`` helper.
* **Category groups.** Fifteen groups, every category mapped into one, nothing renamed.
"""
from __future__ import annotations

import csv
import io
import os
import re

import pytest
from fastapi.testclient import TestClient

from app import budgets, categories, db, networth, plaid_sync, repair, reports, spend, txns
from app.main import app

PASSWORD = "correct horse battery staple"
TODAY = db.local_now().date()
M = budgets.month_key()                     # the household's current month
PREV = budgets.shift_month(M, -1)
MONEY = re.compile(r"[−+-]?\$[\d,]+\.\d{2}")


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


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


def sign_up(client):
    page = client.get("/setup")
    client.post("/setup", data={"csrf": csrf_of(page.text), "household": "The Banana Stand",
                                "name": "Zach", "email": "zach@example.com",
                                "password": PASSWORD, "password2": PASSWORD},
                follow_redirects=False)
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": "zach@example.com",
                                "password": PASSWORD}, follow_redirects=False)
    return client


def add_txn(hid, account, cents, day, merchant="Test", category_id=None, authorized=None,
            external_id=None, transfer=0):
    return db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on, amount_cents,
               merchant, raw_merchant, category_id, is_transfer, category_source,
               external_id, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,'import',?,?,?)""",
        (hid, account, day, authorized, cents, merchant, merchant, category_id, transfer,
         external_id, db.utcnow(), db.utcnow()),
    )


def make_account(hid, name="Everyday Checking", type_="checking", mask="4821", balance=500000):
    return db.execute(
        """INSERT INTO accounts(household_id, institution, name, mask, type, current_balance_cents,
               include_in_net_worth, include_in_budget, is_manual, created_at, updated_at)
           VALUES (?,?,?,?,?,?,1,1,1,?,?)""",
        (hid, "Test Bank", name, mask, type_, balance, db.utcnow(), db.utcnow()),
    )


def household():
    return db.query_one("SELECT id FROM households ORDER BY id")["id"]


def seed_household(client) -> int:
    """Sign up and give the household the full taxonomy (signup seeds 3 buckets only)."""
    sign_up(client)
    hid = household()
    categories.ensure_taxonomy(hid)
    return hid


def to_cents(text: str) -> int:
    negative = text.startswith("−") or text.startswith("-")
    digits = text.replace("−", "").replace("-", "").replace("$", "").replace(",", "")
    value = int(round(float(digits) * 100))
    return -value if negative else value


def money_after(html: str, marker: str, window: int = 260):
    idx = html.find(marker)
    if idx < 0:
        return None
    hit = MONEY.search(html[idx: idx + window])
    return to_cents(hit.group(0)) if hit else None


# ---------------------------------------------------------------- effective date
def test_effective_date_buckets_a_charge_into_the_month_it_was_made(client):
    """Authorised 30 Nov, posted 2 Dec: November's money, on every surface."""
    hid = seed_household(client)
    account = make_account(hid)
    food = categories.create(hid, "Groceries", kind="expense")
    # the boundary charge: authorised in the previous month, posted in this one
    add_txn(hid, account, -10000, f"{M}-02", "Boundary", food, authorized=f"{PREV}-30")
    # a normal charge in this month, no authorised date at all
    add_txn(hid, account, -2000, f"{M}-03", "Plain", food)

    prev_start, prev_end = budgets.month_bounds(PREV)
    this_start, this_end = budgets.month_bounds(M)

    assert spend.totals(hid, prev_start, prev_end)["expense_cents"] == 10000
    assert spend.totals(hid, this_start, this_end)["expense_cents"] == 2000

    monthly = spend.monthly_totals(hid, prev_start, this_end)
    assert monthly[PREV]["expense_cents"] == 10000
    assert monthly[M]["expense_cents"] == 2000

    assert reports.month_summary(hid, PREV)["expense_cents"] == 10000
    assert reports.month_summary(hid, M)["expense_cents"] == 2000
    assert budgets.grid(hid, M)["all_spent_cents"] == 2000
    assert budgets.spent_map(hid)[(PREV, food)] == 10000

    # The ledger's date filter and its Out box use the same date.
    prev_page = txns.summary(hid, {"from": prev_start, "to": prev_end})
    assert prev_page["out"] == -10000
    assert txns.summary(hid, {"from": this_start, "to": this_end})["out"] == -2000

    # Two rows in the period; the list is sorted by effective date, not posted date.
    listed = txns.list_transactions(hid, {"from": prev_start, "to": this_end})
    assert [row["effective_on"] for row in listed["rows"]] == [f"{M}-03", f"{PREV}-30"]
    assert listed["rows"][-1]["posted_on"] == f"{M}-02"


def test_a_manual_row_has_no_authorised_date_and_reads_as_before(client):
    hid = seed_household(client)
    account = make_account(hid)
    txn_id = txns.create(hid, account, f"{M}-05", -1500, "Corner shop")
    row = txns.get_transaction(hid, txn_id)
    assert row["authorized_on"] is None
    assert row["effective_on"] == f"{M}-05"


def test_plaid_sync_stores_both_provider_dates(client):
    hid = seed_household(client)
    account = make_account(hid)
    db.execute("UPDATE accounts SET plaid_account_id = ? WHERE id = ?", ("plaid-1", account))
    item = db.execute(
        "INSERT INTO plaid_items(household_id, plaid_item_id, access_token_enc, institution_name,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (hid, "item-1", "enc", "Test Bank", db.utcnow(), db.utcnow()))
    cats = txns.ensure_system_categories(hid)
    txn = {"transaction_id": "txn-1", "account_id": "plaid-1", "date": "2026-12-02",
           "authorized_date": "2026-11-29", "amount": 25.0, "name": "SHOP",
           "personal_finance_category": {"primary": "FOOD_AND_DRINK"}}
    assert plaid_sync.upsert_transaction(hid, item, txn, cats) == "added"
    row = db.query_one("SELECT posted_on, authorized_on, amount_cents FROM transactions"
                       " WHERE external_id = ?", ("txn-1",))
    assert (row["posted_on"], row["authorized_on"]) == ("2026-12-02", "2026-11-29")
    assert row["amount_cents"] == -2500


def test_backfill_writes_authorized_on_and_nothing_else(client):
    hid = seed_household(client)
    account = make_account(hid)
    cat = categories.create(hid, "Groceries", kind="expense")
    txn_id = add_txn(hid, account, -4200, "2026-12-03", "Shop", cat, external_id="plaid-9")
    before = dict(db.query_one("SELECT * FROM transactions WHERE id = ?", (txn_id,)))

    dry = repair.backfill_authorized_on(hid, apply=False, dates={"plaid-9": "2026-12-01"})
    assert dry["to_write"] == 1 and dry["written"] == 0
    applied = repair.backfill_authorized_on(hid, apply=True, dates={"plaid-9": "2026-12-01"})
    assert applied["written"] == 1

    after = dict(db.query_one("SELECT * FROM transactions WHERE id = ?", (txn_id,)))
    assert after["authorized_on"] == "2026-12-01"
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {"authorized_on"}, changed

    # A second run finds nothing to write.
    again = repair.backfill_authorized_on(hid, apply=True, dates={"plaid-9": "2026-12-01"})
    assert again["to_write"] == 0 and again["written"] == 0

    # A row Plaid has no authorised date for is left alone.
    other = add_txn(hid, account, -1000, "2026-12-04", "NoAuth", cat, external_id="plaid-10")
    repair.backfill_authorized_on(hid, apply=True, dates={"plaid-9": "2026-12-01"})
    assert db.query_one("SELECT authorized_on FROM transactions WHERE id = ?",
                        (other,))["authorized_on"] is None


# ---------------------------------------------------------------- liability signs
def test_a_loan_payment_is_positive_and_interest_is_negative():
    payment = {"amount": 1116.74, "personal_finance_category": {"primary": "LOAN_PAYMENTS"}}
    interest = {"amount": 412.10, "personal_finance_category": {"primary": "INTEREST"}}
    unclear = {"amount": 25.0}
    assert plaid_sync.signed_amount(payment, "mortgage") == 111674
    assert plaid_sync.signed_amount(interest, "mortgage") == -41210
    assert plaid_sync.signed_amount(unclear, "loan") == -2500      # no PFC: provider's sign
    # A card keeps the ledger convention: a purchase is debt up, a payment is debt down.
    purchase = {"amount": 30.0, "personal_finance_category": {"primary": "FOOD_AND_DRINK"}}
    card_payment = {"amount": -500.0, "personal_finance_category": {"primary": "LOAN_PAYMENTS"}}
    assert plaid_sync.signed_amount(purchase, "credit_card") == -3000
    assert plaid_sync.signed_amount(card_payment, "credit_card") == 50000


def test_repair_flips_mis_signed_mortgage_payments_only(client):
    hid = seed_household(client)
    mortgage = make_account(hid, "Home loan", "mortgage", mask="4015", balance=21013348)
    card = make_account(hid, "Card", "credit_card", mask="1343", balance=100000)
    transfer = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Transfer'",
                            (hid,))["id"]
    payment = add_txn(hid, mortgage, -111674, f"{M}-01", "Payment", transfer, transfer=1)
    principal = add_txn(hid, mortgage, -9326, f"{M}-01", "Principal Payment", transfer, transfer=1)
    interest = add_txn(hid, mortgage, -41210, f"{M}-05", "Interest", None, transfer=0)
    purchase = add_txn(hid, card, -3000, f"{M}-02", "Shop", None, transfer=0)

    dry = repair.repair_liability_signs(hid)
    assert dry["candidates"] == 2 and dry["flipped"] == 0

    applied = repair.repair_liability_signs(hid, apply=True)
    assert applied["flipped"] == 2
    sign = {r["id"]: r["amount_cents"] for r in db.query_all(
        "SELECT id, amount_cents FROM transactions")}
    assert sign[payment] == 111674        # debt down
    assert sign[principal] == 9326
    assert sign[interest] == -41210       # interest still raises the debt
    assert sign[purchase] == -3000        # a card purchase is untouched

    # Idempotent: nothing left to flip.
    assert repair.repair_liability_signs(hid)["candidates"] == 0


def test_the_liability_sign_repair_moves_no_money_aggregate(client):
    hid = seed_household(client)
    mortgage = make_account(hid, "Home loan", "mortgage", mask="4015", balance=21013348)
    checking = make_account(hid, "Checking", balance=500000)
    transfer = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Transfer'",
                            (hid,))["id"]
    add_txn(hid, checking, -111674, f"{M}-01", "Payment out", transfer, transfer=1)
    add_txn(hid, mortgage, -111674, f"{M}-01", "Payment", transfer, transfer=1)
    add_txn(hid, mortgage, -3000, f"{M}-06", "Fee", None)

    start, end = budgets.month_bounds(M)
    before = spend.totals(hid, start, end)
    repair.repair_liability_signs(hid, apply=True)
    after = spend.totals(hid, start, end)
    assert before == after, "a transfer was already outside spend; only its sign moved"


# ---------------------------------------------------------------- account identity
def test_account_label_prefers_the_display_name():
    assert networth.account_label({"name": "Cash Flow", "display_name": "Brokerage"}) == "Brokerage"
    assert networth.account_label({"name": "Cash Flow", "display_name": None}) == "Cash Flow"
    assert networth.account_label({"name": "", "display_name": " "}) == "Account"


def test_owner_label_is_shared_or_a_person():
    assert networth.owner_label(0, ["Mariana", "Zach"]) == "Shared"
    assert networth.owner_label(1, ["Mariana", "Zach"]) == "Mariana"
    assert networth.owner_label(2, ["Mariana", "Zach"]) == "Zach"
    assert networth.owner_label(2, ["Mariana"]) == "Person 2"


def test_a_display_name_shows_on_the_list_and_the_account_page(client):
    hid = seed_household(client)
    account = make_account(hid, "Cash Flow", "brokerage", mask="0626")
    assert networth.get_account(hid, account)["label"] == "Cash Flow"

    page = client.get(f"/accounts/{account}")
    client.post(f"/accounts/{account}/edit", data={
        "csrf": csrf_of(page.text), "type": "brokerage", "name": "Cash Flow",
        "display_name": "Schwab Brokerage", "institution": "Test Bank", "mask": "0626",
        "credit_limit": "", "include_net": "on", "include_budget": "on",
        "include_portfolio": "on", "tax_treatment": "", "owner_person": "0",
    }, follow_redirects=False)

    row = networth.get_account(hid, account)
    assert row["label"] == "Schwab Brokerage"
    assert row["name"] == "Cash Flow"            # the bank's name is kept
    assert row["owner_label"] == "Shared"

    listing = client.get("/accounts?tab=list").text
    assert "Schwab Brokerage" in listing
    assert "Cash Flow" in listing                # the subtitle still names the source
    assert "Shared" in listing

    detail = client.get(f"/accounts/{account}").text
    assert "<h1>Schwab Brokerage</h1>" in detail
    assert "Cash Flow" in detail


def test_a_renamed_account_is_labelled_in_the_ledger(client):
    hid = seed_household(client)
    account = make_account(hid, "REGULAR SAVINGS", "savings", mask="7616")
    db.execute("UPDATE accounts SET display_name = ? WHERE id = ?", ("Emergency Fund", account))
    add_txn(hid, account, -1000, f"{M}-04", "Shop")
    listed = txns.list_transactions(hid, {"from": f"{M}-01", "to": f"{M}-28"})
    assert listed["rows"][0]["account_name"] == "Emergency Fund"
    assert spend.between(hid, f"{M}-01", f"{M}-28")[0]["account_name"] == "Emergency Fund"


# ---------------------------------------------------------------- category groups
def test_every_category_lands_in_one_of_the_fifteen_groups(client):
    hid = seed_household(client)
    categories.ensure_taxonomy(hid)
    flat = categories.list_categories(hid)
    assert len(categories.GROUPS) == 15
    assert {c["group_name"] for c in flat} <= set(categories.GROUPS)
    assert all(c["group_name"] for c in flat), "no category may be group-less"

    by_name = {c["name"]: c["group_name"] for c in flat}
    assert by_name["Groceries"] == "Food & Dining"
    assert by_name["Coffee"] == "Food & Dining"
    assert by_name["Rent / Mortgage"] == "Housing"
    assert by_name["Gas"] == "Auto & Transport"
    assert by_name["Paycheck"] == "Income"
    assert by_name["Transfer"] == "Transfers"
    assert by_name["School"] == "Education"
    assert by_name["Medical"] == "Health & Wellness"

    groups = categories.by_group(hid)
    order = {name: index for index, name in enumerate(categories.GROUPS)}
    positions = [order[g["name"]] for g in groups]
    assert positions == sorted(positions), "groups come back in Monarch's order"
    assert any(g["name"] == "Food & Dining" and
               {c["name"] for c in g["categories"]} >= {"Groceries", "Coffee"}
               for g in groups)


def test_groups_never_rename_or_refile_anything(client):
    hid = seed_household(client)
    categories.ensure_taxonomy(hid)
    before = {c["id"]: (c["name"], c["kind"], c["parent_id"])
              for c in categories.list_categories(hid, include_archived=True)}
    categories.ensure_groups(hid)                    # a second run, as a page view would
    after = {c["id"]: (c["name"], c["kind"], c["parent_id"])
             for c in categories.list_categories(hid, include_archived=True)}
    assert before == after
    assert db.query_one("SELECT COUNT(*) AS n FROM category_groups")["n"] == 15


def test_a_category_the_household_adds_is_mapped_on_the_next_pass(client):
    hid = seed_household(client)
    categories.ensure_taxonomy(hid)
    cat = categories.create(hid, "Restaurants & Bars", kind="expense")
    assert categories.get_category(hid, cat)["group_name"] is None
    categories.ensure_groups(hid)
    assert categories.get_category(hid, cat)["group_name"] == "Food & Dining"
    # an unknown name still gets a group rather than nothing
    odd = categories.create(hid, "Model trains", kind="expense")
    categories.ensure_groups(hid)
    assert categories.get_category(hid, odd)["group_name"] == "Other"


def test_an_archived_category_keeps_its_group(client):
    hid = seed_household(client)
    categories.ensure_taxonomy(hid)
    cat = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Coffee'",
                       (hid,))["id"]
    categories.archive(hid, cat)
    categories.ensure_groups(hid)
    assert categories.get_category(hid, cat)["group_name"] == "Food & Dining"
    assert cat in {c["id"] for g in categories.by_group(hid, include_archived=True)
                   for c in g["categories"]}


def test_the_categories_page_prints_the_group(client):
    sign_up(client)
    html = client.get("/categories").text
    assert "cat-grp" in html
    assert "Food &amp; Dining" in html or "Food & Dining" in html


# ---------------------------------------------------------------- the file & the pages
def test_the_csv_export_carries_both_dates(client):
    hid = seed_household(client)
    account = make_account(hid)
    cat = categories.create(hid, "Groceries", kind="expense")
    add_txn(hid, account, -1000, f"{M}-02", "Shop", cat, authorized=f"{M}-01")
    body = client.get(f"/reports/export.csv?month={M}").text
    header = next(csv.reader(io.StringIO(body)))
    assert header[:2] == ["Date", "Merchant"]
    assert "Posted" in header and "Authorized" in header
    line = next(csv.DictReader(io.StringIO(body)))
    assert line["Date"] == f"{M}-01"
    assert line["Posted"] == f"{M}-02"
    assert line["Authorized"] == f"{M}-01"


def test_every_page_reconciles_when_a_charge_crosses_the_boundary(client):
    """Home == Reports == Budget header == ledger Out, on the effective date."""
    hid = seed_household(client)
    account = make_account(hid)
    income = db.query_one("SELECT id FROM categories WHERE household_id = ? AND name = 'Income'",
                          (hid,))["id"]
    food = categories.create(hid, "Groceries", kind="expense")
    add_txn(hid, account, 500000, f"{M}-01", "Payroll", income)
    add_txn(hid, account, -10000, f"{M}-02", "Boundary", food, authorized=f"{PREV}-30")
    add_txn(hid, account, -2000, f"{M}-03", "Plain", food)

    assert reports.month_summary(hid, M)["expense_cents"] == 2000
    assert budgets.grid(hid, M)["all_spent_cents"] == 2000
    start, end = budgets.month_bounds(M)
    assert txns.summary(hid, {"from": start, "to": end})["out"] == -2000

    assert money_after(client.get("/").text, "This month") == 2000
    report_page = client.get(f"/reports?month={M}").text
    totals = report_page.split('class="totals report-totals"', 1)[1][:1200]
    # P3 gave the tiles Monarch's labels ("Total expenses"); the numbers are unchanged.
    assert money_after(totals, "Total expenses") == 2000
    assert money_after(client.get(f"/budget?month={M}").text, "data-budget-spent") == 2000
    ledger = client.get(f"/transactions?from={start}&to={end}").text
    assert money_after(ledger, "stat-out") == 2000
