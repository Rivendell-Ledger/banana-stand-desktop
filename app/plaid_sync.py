"""Apply Plaid data to the local ledger: accounts, balances, transactions."""
from __future__ import annotations

import logging
import time
from datetime import date

from . import csv_import, db, networth, plaid, portfolio, prefs, rules, txns

logger = logging.getLogger("banana.plaid")

REFRESH_SETTLE_SECONDS = 6   # give the institution a moment to answer the refresh
MAX_PAGES = 20

TYPE_MAP = {
    ("depository", "checking"): "checking",
    ("depository", "savings"): "savings",
    ("depository", "cd"): "savings",
    ("depository", "money market"): "savings",
    ("depository", "hsa"): "hsa",
    ("credit", "credit card"): "credit_card",
    ("loan", "mortgage"): "mortgage",
    ("loan", "student"): "loan",
    ("loan", "auto"): "loan",
    ("loan", "personal"): "loan",
    ("investment", "brokerage"): "brokerage",
    ("investment", "401k"): "retirement",
    ("investment", "ira"): "retirement",
    ("investment", "roth"): "retirement",
    ("investment", "roth 401k"): "retirement",
    ("investment", "529"): "529",
}


def local_type(account: dict) -> str:
    kind = (account.get("type") or "").lower()
    sub = (account.get("subtype") or "").lower()
    if (kind, sub) in TYPE_MAP:
        return TYPE_MAP[(kind, sub)]
    if kind == "depository":
        return "checking"
    if kind == "investment":
        return "brokerage"
    if kind == "credit":
        return "credit_card"
    if kind == "loan":
        return "loan"
    return "other_asset"


def cents(amount) -> int:
    try:
        return int(round(float(amount) * 100))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- accounts
def import_accounts(household_id: int, item_pk: int, choices: list[dict]) -> dict:
    """Create or link local accounts for a freshly linked Item.

    choices: [{"plaid_account_id", "mode": "new"|"existing"|"skip", "account_id"?}]
    """
    now = db.utcnow()
    created = linked = skipped = 0
    for choice in choices:
        plaid_id = choice.get("plaid_account_id")
        mode = choice.get("mode") or "new"
        if not plaid_id or mode == "skip":
            skipped += 1
            continue
        acct = choice.get("plaid_account") or {}
        if mode == "existing" and choice.get("account_id"):
            db.execute(
                "UPDATE accounts SET plaid_item_id = ?, plaid_account_id = ?, is_manual = 0, updated_at = ?"
                " WHERE id = ? AND household_id = ?",
                (acct.get("item_id"), plaid_id, now, int(choice["account_id"]), household_id),
            )
            linked += 1
            continue

        balance = cents((acct.get("balances") or {}).get("current"))
        # A liability is stored as a positive magnitude when money is owed, but an
        # overpaid card reports a negative balance — that is a credit, not $200 more debt.
        # Never abs() it.
        cur = db.execute(
            """INSERT INTO accounts(household_id, institution, name, mask, type, currency,
                   current_balance_cents, available_balance_cents, include_in_net_worth,
                   include_in_budget, is_manual, manual_balance_as_of, plaid_item_id,
                   plaid_account_id, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (household_id, acct.get("_institution"), acct.get("name") or "Account",
             (acct.get("mask") or "")[-4:] or None, local_type(acct),
             (acct.get("balances") or {}).get("iso_currency_code") or "USD",
             balance, cents((acct.get("balances") or {}).get("available")),
             1, 0 if local_type(acct) in networth.LIABILITY_TYPES else 1, 0,
             db.local_today().isoformat(), acct.get("item_id"), plaid_id, now, now),
        )
        account_id = cur if isinstance(cur, int) else getattr(cur, "lastrowid", None)
        created += 1
    networth.recalc(household_id)
    return {"created": created, "linked": linked, "skipped": skipped}


def refresh_balances(household_id: int, access_token: str) -> int:
    accounts = plaid.accounts_get(access_token)
    today = db.local_today().isoformat()
    updated = 0
    for acct in accounts:
        row = db.query_one(
            "SELECT id, type FROM accounts WHERE household_id = ? AND plaid_account_id = ?"
            " AND archived_at IS NULL",
            (household_id, acct.get("account_id")),
        )
        if row is None:
            continue
        balance = cents((acct.get("balances") or {}).get("current"))
        # Same rule as the link path: a negative balance on a liability is a credit.
        db.execute(
            "UPDATE accounts SET current_balance_cents = ?, available_balance_cents = ?,"
            " manual_balance_as_of = ?, updated_at = ? WHERE id = ?",
            (balance, cents((acct.get("balances") or {}).get("available")), today, db.utcnow(), row["id"]),
        )
        networth.record_balance(row["id"], balance, today, source="plaid")
        updated += 1
    if updated:
        networth.recalc(household_id)
    return updated


# ---------------------------------------------------------------- transactions
# Plaid files every movement between the household's own accounts under one of these
# primaries. `LOAN_PAYMENTS_*` is a card or loan payment, not spending: importing it as
# an expense counts it on top of the purchases it settles (the classic double count).
MONEY_MOVEMENT_PFC = ("TRANSFER", "LOAN_PAYMENTS")

# The ledger's sign states what happened to the account, not which way the money moved
# on the wire: a liability is stored as a positive magnitude and the row says whether
# the debt went up or down.
#   asset          negative = money out, positive = money in
#   credit card    negative = debt up (a purchase), positive = debt down (a payment)
#   loan/mortgage  positive = debt down (a payment), negative = debt up (interest, fees)
# The two loan institutions on this ledger disagree about which way Plaid prints a
# payment, so a lender row is signed by what it *is*: a payment (PFC LOAN_PAYMENTS or
# TRANSFER) reduces the debt and is stored positive, anything else on the loan is
# interest or a fee and is stored negative. A payload with no PFC at all keeps the
# provider's sign, so an unknown shape cannot invent a flip.
LENDER_TYPES = ("loan", "mortgage")
PAYMENT_PFC = ("LOAN_PAYMENTS", "TRANSFER")


def signed_amount(txn: dict, account_type: str | None) -> int:
    """Local cents for one Plaid transaction, on the ledger's sign convention."""
    amount = cents(txn.get("amount"))
    pfc = ((txn.get("personal_finance_category") or {}).get("primary") or "").upper()
    if (account_type or "") in LENDER_TYPES:
        if pfc.startswith(PAYMENT_PFC):
            return abs(amount)
        if pfc:
            return -abs(amount)
    return -amount


def _category_for(txn: dict, cats: dict[str, int],
                  account_type: str | None = None) -> tuple[int | None, bool]:
    pfc = ((txn.get("personal_finance_category") or {}).get("primary") or "").upper()
    if pfc.startswith(MONEY_MOVEMENT_PFC):
        return cats.get("Transfer"), True
    if pfc == "INCOME":
        # A credit on a card or loan is that account being paid down or a refund of a
        # purchase — never household income. Leave it for review instead of miscounting it.
        if (account_type or "") in networth.LIABILITY_TYPES:
            return cats.get("Uncategorized"), False
        return cats.get("Income"), False
    return cats.get("Uncategorized"), False


def upsert_transaction(household_id: int, item_pk: int, txn: dict, cats: dict[str, int]) -> str:
    external_id = txn.get("transaction_id")
    account = db.query_one(
        "SELECT id, type FROM accounts WHERE household_id = ? AND plaid_account_id = ?",
        (household_id, txn.get("account_id")),
    )
    if not external_id or account is None:
        return "skipped"

    # Plaid: positive amount = money out. Local: negative = money out — except on a
    # loan/mortgage, where the sign states the debt's direction (see `signed_amount`).
    amount = signed_amount(txn, account["type"])
    merchant = (txn.get("merchant_name") or txn.get("name") or "Unknown").strip()[:120]
    # Both provider dates are kept: `date` is when the bank posted it, `authorized_date`
    # is when the household made the charge, and the effective date prefers the latter.
    posted_on = txn.get("date") or txn.get("authorized_date") or db.local_today().isoformat()
    authorized_on = txn.get("authorized_date") or None
    category_id, is_transfer = _category_for(txn, cats, account["type"])
    now = db.utcnow()
    # Preferences, honoured where the row is created: a bank row is "new", and whether it
    # asks for a review is the household's choice.
    prefs_now = prefs.for_household(household_id)
    needs_review = 0
    if prefs_now.get("mark_new_review"):
        needs_review = 1
    if category_id in (None, cats.get("Uncategorized")) and prefs_now.get("mark_uncategorized_review"):
        needs_review = 1

    row = db.query_one(
        "SELECT id FROM transactions WHERE household_id = ? AND external_id = ?",
        (household_id, external_id),
    )
    if row:
        # A `modified` event updates the bank's facts only. It must never undo a human
        # decision: a split parent keeps its NULL category, a manual category stands
        # (including a deliberate "Uncategorized"), a manual row's transfer flag follows
        # its category kind, and a deletion stays deleted.
        db.execute(
            """UPDATE transactions SET account_id = ?, posted_on = ?,
                   authorized_on = COALESCE(?, authorized_on), amount_cents = ?, merchant = ?,
                   category_id = CASE
                       WHEN EXISTS (SELECT 1 FROM transaction_splits s
                                    WHERE s.transaction_id = transactions.id) THEN category_id
                       WHEN category_source = 'manual' THEN category_id
                       WHEN category_id IS NULL OR category_id = ? THEN ?
                       ELSE category_id END,
                   is_pending = ?,
                   is_transfer = CASE
                       WHEN category_source = 'manual' AND (SELECT kind FROM categories
                            WHERE id = transactions.category_id) IS NOT NULL
                         THEN CASE WHEN (SELECT kind FROM categories
                              WHERE id = transactions.category_id) = 'transfer' THEN 1 ELSE 0 END
                       WHEN is_transfer = 1 THEN 1
                       WHEN ? = 1 THEN 1
                       ELSE 0 END,
                   plaid_item_id = ?, updated_at = ?
               WHERE id = ?""",
            (account["id"], posted_on, authorized_on, amount, merchant,
             cats.get("Uncategorized"), category_id,
             1 if txn.get("pending") else 0,
             1 if is_transfer else 0, item_pk, now, row["id"]),
        )
        # A merchant can change on an authorisation that later posts; re-run the
        # rules while the row is still uncategorised.
        current = db.query_one("SELECT category_id FROM transactions WHERE id = ?",
                               (row["id"],))["category_id"]
        if current is None or current == cats.get("Uncategorized"):
            rules.apply_to_transaction(household_id, row["id"])
        return "modified"

    # A statement imported before this account was connected may already hold the same
    # charge. Adopt that row (it keeps the household's category and notes) instead of
    # inserting a twin that would double the amount in every report.
    fp = csv_import.fingerprint(account["id"], posted_on, amount, merchant)
    twin = db.query_one(
        "SELECT id, category_source FROM transactions WHERE household_id = ? AND fingerprint = ?"
        " AND external_id IS NULL AND deleted_at IS NULL",
        (household_id, fp),
    )
    if twin is not None:
        db.execute(
            """UPDATE transactions SET external_id = ?, plaid_item_id = ?, is_pending = ?,
                   authorized_on = COALESCE(?, authorized_on),
                   is_transfer = CASE WHEN category_source = 'manual' THEN is_transfer ELSE ? END,
                   updated_at = ? WHERE id = ?""",
            (external_id, item_pk, 1 if txn.get("pending") else 0, authorized_on,
             1 if is_transfer else 0, now, twin["id"]),
        )
        if txn.get("pending_transaction_id"):
            mark_removed(household_id, txn["pending_transaction_id"])
        return "modified"

    txn_id = db.execute(
        """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on, amount_cents,
               merchant, category_id, category_source, is_pending, is_transfer, plaid_item_id,
               external_id, needs_review, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,'plaid',?,?,?,?,?,?,?)""",
        (household_id, account["id"], posted_on, authorized_on, amount, merchant, category_id,
         1 if txn.get("pending") else 0, 1 if is_transfer else 0, item_pk, external_id,
         needs_review, now, now),
    )
    # Only rows the provider left uncategorised go through the rules: Transfer and
    # Income are already deliberate mappings.
    if category_id == cats.get("Uncategorized"):
        rules.apply_to_transaction(household_id, txn_id)
    # A posted row supersedes its authorisation. Plaid sends the posted transaction under a new
    # id and points back at the pending one; if that `removed` event is ever missed the
    # authorisation would linger, and since pending charges count toward spend it would double.
    superseded = txn.get("pending_transaction_id")
    if superseded:
        mark_removed(household_id, superseded)
    return "added"


def mark_removed(household_id: int, external_id: str) -> bool:
    row = db.query_one(
        "SELECT id FROM transactions WHERE household_id = ? AND external_id = ? AND deleted_at IS NULL",
        (household_id, external_id),
    )
    if row is None:
        return False
    db.execute("UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE id = ?",
               (db.utcnow(), db.utcnow(), row["id"]))
    return True


# ---------------------------------------------------------------- item sync
def _tally(summary: dict, result: str) -> None:
    """Count what the upsert actually did, not which list the event arrived in.

    A replayed `added` page comes back as "modified"; counting by the source list
    would report a partial replay as "nothing happened".
    """
    if result in ("added", "modified"):
        summary[result] += 1
    elif result == "skipped":
        summary["skipped"] += 1


def sync_item(household_id: int, item: dict) -> dict:
    """Run /transactions/sync to exhaustion for one Item. Returns a summary."""
    item_pk = item["id"]
    summary = {"added": 0, "modified": 0, "removed": 0, "skipped": 0, "pages": 0, "error": None}
    try:
        token = plaid.decrypt_token(item["access_token_enc"])
        cats = txns.ensure_system_categories(household_id)
        cursor = item.get("cursor")
        for _ in range(MAX_PAGES):
            page = plaid.transactions_sync(token, cursor)
            summary["pages"] += 1
            for txn in page.get("added", []):
                _tally(summary, upsert_transaction(household_id, item_pk, txn, cats))
            for txn in page.get("modified", []):
                _tally(summary, upsert_transaction(household_id, item_pk, txn, cats))
            for txn in page.get("removed", []):
                if mark_removed(household_id, txn.get("transaction_id", "")):
                    summary["removed"] += 1
            cursor = page.get("next_cursor") or cursor
            if not page.get("has_more"):
                break

        refresh_balances(household_id, token)
        if item.get("holdings_synced_at"):
            # The Item already consented to investments; keep positions fresh too.
            sync_holdings(household_id, item)
        note = f"{summary['added']} new · {summary['modified']} updated · {summary['removed']} removed"
        if summary["skipped"]:
            note += f" · {summary['skipped']} skipped (unmapped accounts)"
        if summary["skipped"]:
            # Do not move the cursor past transactions for an account the household has
            # not mapped: Plaid will not send them again, so the history would be lost.
            # The next sync replays these pages; the rows already written are idempotent.
            db.execute(
                "UPDATE plaid_items SET status = 'good', error_code = NULL,"
                " last_sync_at = ?, last_sync_summary = ?, updated_at = ? WHERE id = ?",
                (db.utcnow(), note, db.utcnow(), item_pk),
            )
        else:
            db.execute(
                "UPDATE plaid_items SET cursor = ?, status = 'good', error_code = NULL,"
                " last_sync_at = ?, last_sync_summary = ?, updated_at = ? WHERE id = ?",
                (cursor, db.utcnow(), note, db.utcnow(), item_pk),
            )
        # The dashboard's notification thresholds are evaluated on the sync that could
        # have crossed them. Best effort: a bell problem never fails a sync.
        from . import notify
        notify.hook(household_id)
        return summary
    except plaid.PlaidError as exc:
        status = "login_required" if exc.code in {"ITEM_LOGIN_REQUIRED", "INVALID_ACCESS_TOKEN"} else "error"
        db.execute(
            "UPDATE plaid_items SET status = ?, error_code = ?, updated_at = ? WHERE id = ?",
            (status, exc.code, db.utcnow(), item_pk),
        )
        summary["error"] = exc.code
        logger.warning("sync failed for item %s: %s", item_pk, exc.code)
        return summary
    except Exception as exc:  # noqa: BLE001 — any failure must leave a visible status
        # A sqlite3.IntegrityError from the unique index or a malformed payload used to
        # escape here, leaving the Item marked `good` after a failed sync. Record it,
        # then return the summary: the caller (webhook, timer, CLI) must not 500.
        code = type(exc).__name__
        db.execute(
            "UPDATE plaid_items SET status = 'error', error_code = ?, updated_at = ? WHERE id = ?",
            (code, db.utcnow(), item_pk),
        )
        summary["error"] = code
        logger.exception("sync failed for item %s", item_pk)
        return summary


# ---------------------------------------------------------------- market polls
def poll_market(household_id: int) -> list[dict]:
    """Refresh balances + positions for every Item, without touching transactions.

    Positions only change when the institution says so, so this spends one of the
    Item's 20 daily /investments/refresh calls, waits for the pull to land, then
    re-reads holdings and balances. Errors stay per-Item: one stale login must not
    stop the rest of the poll.
    """
    out: list[dict] = []
    items = db.query_all(
        "SELECT * FROM plaid_items WHERE household_id = ? AND status != 'login_required'",
        (household_id,))
    for row in items:
        item = dict(row)
        result = {"item": item["institution_name"], "refreshed": False,
                  "balances": 0, "holdings": 0, "error": None}
        try:
            token = plaid.decrypt_token(item["access_token_enc"])
            if item.get("holdings_synced_at"):
                try:
                    plaid.refresh_investments(token)
                    result["refreshed"] = True
                    time.sleep(REFRESH_SETTLE_SECONDS)
                except plaid.PlaidError as exc:
                    # 429 / PRODUCT_NOT_READY: the cached copy is still usable.
                    result["error"] = exc.code
            result["balances"] = refresh_balances(household_id, token)
            if item.get("holdings_synced_at"):
                summary = sync_holdings(household_id, item)
                result["holdings"] = summary["holdings"]
                if summary["error"] and not result["error"]:
                    result["error"] = summary["error"]
        except plaid.PlaidError as exc:
            result["error"] = exc.code
        except Exception as exc:  # noqa: BLE001
            logger.warning("market poll failed for item %s: %s", item["id"], type(exc).__name__)
            result["error"] = "error"
        out.append(result)
    return out


# ---------------------------------------------------------------- investments
SECURITY_KINDS = {
    "equity": "stock",
    "etf": "etf",
    "mutual fund": "fund",
    "fixed income": "bond",
    "bond": "bond",
    "cash": "cash",
    "derivative": "other",
    "loan": "other",
    "other": "other",
}


def sync_holdings(household_id: int, item: dict) -> dict:
    """Pull /investments/holdings/get into the Portfolio.

    Plaid stays the source of truth for these rows: they are written with
    source='plaid' so the Portfolio form leaves them alone, and the account
    balance keeps coming from the institution rather than the sum of positions.
    """
    summary = {"securities": 0, "holdings": 0, "removed": 0, "error": None}
    try:
        token = plaid.decrypt_token(item["access_token_enc"])
        body = plaid.investments_holdings_get(token)
    except plaid.PlaidError as exc:
        summary["error"] = exc.code
        logger.warning("holdings sync failed for item %s: %s", item["id"], exc.code)
        return summary

    securities = {s.get("security_id"): s for s in body.get("securities", [])}
    accounts = {
        a["plaid_account_id"]: a
        for a in db.query_all(
            "SELECT id, plaid_account_id FROM accounts WHERE household_id = ?"
            " AND plaid_item_id = ? AND archived_at IS NULL",
            (household_id, item["plaid_item_id"]),
        )
    }
    now = db.utcnow()
    today = db.local_today().isoformat()
    seen: dict[int, set[int]] = {}

    for pos in body.get("holdings", []):
        account = accounts.get(pos.get("account_id"))
        if account is None:
            continue
        sec = securities.get(pos.get("security_id")) or {}
        symbol = (sec.get("ticker_symbol") or "").strip().upper()
        if not symbol:
            # Money-market and other untickered positions still need a stable key.
            symbol = "SEC-" + str(pos.get("security_id") or "")[:8].upper()
        kind = SECURITY_KINDS.get((sec.get("type") or "").lower(), "other")
        security_id = portfolio.ensure_security(
            household_id, symbol, sec.get("name") or sec.get("official_name"), kind
        )
        if sec.get("security_id"):
            db.execute("UPDATE securities SET external_id = ? WHERE id = ?",
                       (sec["security_id"], security_id))

        qty = float(pos.get("quantity") or 0)
        price = cents(pos.get("institution_price"))
        # Plaid's cost_basis is the position's total cost, not per share. Cash has
        # none at all, and an unknown basis is best reported flat, not as pure gain.
        cost = cents(pos.get("cost_basis")) or int(round(qty * price))
        existing = db.query_one(
            "SELECT id FROM holdings WHERE account_id = ? AND security_id = ?",
            (account["id"], security_id),
        )
        if existing:
            db.execute(
                "UPDATE holdings SET quantity = ?, cost_basis_cents = ?, price_cents = ?,"
                " priced_on = ?, source = 'plaid', updated_at = ? WHERE id = ?",
                (qty, cost, price, today, now, existing["id"]),
            )
            holding_id = existing["id"]
        else:
            holding_id = db.execute(
                "INSERT INTO holdings(household_id, account_id, security_id, quantity,"
                " cost_basis_cents, price_cents, priced_on, source, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,'plaid',?,?)",
                (household_id, account["id"], security_id, qty, cost, price, today, now, now),
            )
            summary["securities"] += 1
        seen.setdefault(account["id"], set()).add(holding_id)
        summary["holdings"] += 1

    # Positions sold out of the account disappear from the response; drop our copies.
    for account in accounts.values():
        keep = seen.get(account["id"], set())
        rows = db.query_all(
            "SELECT id FROM holdings WHERE account_id = ? AND source = 'plaid'",
            (account["id"],),
        )
        for row in rows:
            if row["id"] not in keep:
                db.execute("DELETE FROM holdings WHERE id = ?", (row["id"],))
                summary["removed"] += 1

    db.execute("UPDATE plaid_items SET holdings_synced_at = ?, updated_at = ? WHERE id = ?",
               (now, now, item["id"]))
    return summary