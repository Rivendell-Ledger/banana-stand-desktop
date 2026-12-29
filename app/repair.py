"""One-off ledger repairs: idempotent, counted, and safe to run twice.

Each function reports what it would change before changing anything, and prints only
counts and sums — never a merchant name or an account number. They exist because the
ingestion bugs fixed alongside them left rows in a state the new code would never
create; the pre-fix backup is the undo.
"""
from __future__ import annotations

from . import db, money, txns

CHUNK = 400


def _rows(sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in db.query_all(sql, params)]


def _chunks(ids: list[int]) -> list[list[int]]:
    return [ids[i:i + CHUNK] for i in range(0, len(ids), CHUNK)]


# ---------------------------------------------------------------- transfer flags
def flag_mismatches(household_id: int) -> dict:
    """Rows whose `is_transfer` disagrees with their category's kind.

    A category of kind `transfer` means the row is a transfer; any other kind means it
    is not. Rows with no category (split parents) are left alone: their lines decide.
    """
    down = _rows(
        """SELECT t.id, t.amount_cents FROM transactions t JOIN categories c ON c.id = t.category_id
           WHERE t.household_id = ? AND t.deleted_at IS NULL AND t.is_transfer = 1
             AND c.kind <> 'transfer' ORDER BY t.id""",
        (household_id,),
    )
    up = _rows(
        """SELECT t.id, t.amount_cents FROM transactions t JOIN categories c ON c.id = t.category_id
           WHERE t.household_id = ? AND t.deleted_at IS NULL AND t.is_transfer = 0
             AND c.kind = 'transfer' ORDER BY t.id""",
        (household_id,),
    )
    return {"down": down, "up": up}


def repair_transfer_flags(household_id: int, apply: bool = False) -> dict:
    """Make `is_transfer` follow the category kind in both directions."""
    found = flag_mismatches(household_id)
    down_ids = [r["id"] for r in found["down"]]
    up_ids = [r["id"] for r in found["up"]]
    caused_spend = -sum(int(r["amount_cents"]) for r in found["down"])
    if apply:
        now = db.utcnow()
        with db.session_scope() as conn:
            for ids, val in ((down_ids, 0), (up_ids, 1)):
                for chunk in _chunks(ids):
                    marks = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"UPDATE transactions SET is_transfer = ?, updated_at = ? WHERE id IN ({marks})",
                        tuple([val, now] + chunk),
                    )
    return {
        "cleared": len(down_ids),
        "set": len(up_ids),
        "cents_now_spend": caused_spend,
        "applied": bool(apply),
    }


# ---------------------------------------------------------------- transfer pairs
def repair_transfer_pairs(household_id: int, apply: bool = False) -> dict:
    """Backfill `transfer_peer_id` for unambiguous 1:1 pairs, same amount, ±3 days.

    Only pairs where each leg is the other's single candidate are linked; anything
    ambiguous stays unpaired and is reported as such.
    """
    before = txns.unmatched_transfers(household_id)
    paired = txns.link_unmatched_transfers(household_id) if apply else 0
    if not apply:
        # Simulate: count how many would link, without writing.
        candidates = txns.unmatched_transfers(household_id)
        would = _count_pairs(household_id)
        return {"unmatched_before": before, "pairs": would, "rows": would * 2,
                "unmatched_after": candidates - would * 2, "applied": False}
    after = txns.unmatched_transfers(household_id)
    return {"unmatched_before": before, "pairs": paired, "rows": paired * 2,
            "unmatched_after": after, "applied": True}


def _count_pairs(household_id: int) -> int:
    """How many pairs `link_unmatched_transfers` would write, counted read-only."""
    rows = _rows(
        "SELECT id, account_id, amount_cents, COALESCE(authorized_on, posted_on) AS effective_on"
        " FROM transactions"
        " WHERE household_id = ? AND deleted_at IS NULL AND is_transfer = 1"
        " AND transfer_peer_id IS NULL ORDER BY COALESCE(authorized_on, posted_on), id",
        (household_id,),
    )
    taken: set[int] = set()
    pairs = 0
    for row in rows:
        if row["id"] in taken:
            continue
        mates = txns._peer_candidates(household_id, row)
        mates = [m for m in mates if m["id"] not in taken]
        if len(mates) != 1:
            continue
        back = [m for m in txns._peer_candidates(household_id, mates[0]) if m["id"] not in taken]
        if len(back) == 1 and back[0]["id"] == row["id"]:
            taken.add(row["id"])
            taken.add(mates[0]["id"])
            pairs += 1
    return pairs


# ---------------------------------------------------------------- loan payments
PFC_COLUMNS = ("pfc", "personal_finance_category", "plaid_pfc", "provider_category")


def repair_loan_payments(household_id: int, apply: bool = False) -> dict:
    """Re-file card/loan payments that were imported as spend or income.

    Only rows whose PFC is still recorded can be identified without guessing, so this
    is a no-op when the ledger does not store the provider category at all.
    """
    columns = {r["name"] for r in db.query_all("PRAGMA table_info(transactions)")}
    column = next((c for c in PFC_COLUMNS if c in columns), None)
    if column is None:
        return {"candidates": 0, "reclassified": 0, "applied": False,
                "reason": "the ledger does not store the provider category"}
    transfer = txns.ensure_system_categories(household_id).get("Transfer")
    rows = _rows(
        f"""SELECT t.id FROM transactions t
            WHERE t.household_id = ? AND t.deleted_at IS NULL
              AND upper(t.{column}) LIKE 'LOAN_PAYMENTS%'
              AND (t.is_transfer = 0 OR t.category_id IS NOT ?)""",
        (household_id, transfer),
    )
    ids = [r["id"] for r in rows]
    if apply and ids and transfer:
        now = db.utcnow()
        with db.session_scope() as conn:
            for chunk in _chunks(ids):
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE transactions SET category_id = ?, is_transfer = 1,"
                    f" category_source = 'plaid', updated_at = ? WHERE id IN ({marks})",
                    tuple([transfer, now] + chunk),
                )
    return {"candidates": len(ids), "reclassified": len(ids) if apply else 0,
            "applied": bool(apply), "reason": None}


# ---------------------------------------------------------------- split parents
def split_parent_categories(household_id: int) -> list[dict]:
    """Parents that kept a category while carrying split lines.

    The rule is one or the other: the lines are the categorisation. A parent that
    still holds a category double counts in any report that reads it.
    """
    return _rows(
        """SELECT t.id, t.amount_cents FROM transactions t
           WHERE t.household_id = ? AND t.category_id IS NOT NULL
             AND EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = t.id)
           ORDER BY t.id""",
        (household_id,),
    )


def repair_split_parent_categories(household_id: int, apply: bool = False) -> dict:
    """Null a split parent's category; the lines become the only attribution."""
    rows = split_parent_categories(household_id)
    ids = [r["id"] for r in rows]
    if apply and ids:
        now = db.utcnow()
        with db.session_scope() as conn:
            for chunk in _chunks(ids):
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE transactions SET category_id = NULL, updated_at = ?"
                    f" WHERE id IN ({marks})",
                    tuple([now] + chunk),
                )
    return {"candidates": len(ids), "cleared": len(ids) if apply else 0,
            "applied": bool(apply)}


# ---------------------------------------------------------------- liability signs
def liability_sign_rows(household_id: int) -> list[dict]:
    """Loan/mortgage money movements stored with the wrong sign.

    A payment on a liability reduces the debt, so it is a **positive** amount on that
    account; interest and fees raise the debt and stay negative. Before this rule the
    mortgage was imported with the payment negative (the provider prints it that way),
    which read as more debt rather than less. Only rows already known to be money
    movements are touched — a purchase on a card is legitimately negative.
    """
    return _rows(
        """SELECT t.id, t.amount_cents FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.household_id = ? AND t.deleted_at IS NULL
             AND a.type IN ('loan', 'mortgage')
             AND (t.is_transfer = 1 OR (SELECT kind FROM categories c
                                         WHERE c.id = t.category_id) = 'transfer')
             AND t.amount_cents < 0
           ORDER BY t.id""",
        (household_id,),
    )


def repair_liability_signs(household_id: int, apply: bool = False) -> dict:
    """Flip a mis-signed payment on a loan/mortgage to positive. Idempotent."""
    rows = liability_sign_rows(household_id)
    ids = [r["id"] for r in rows]
    cents = -sum(int(r["amount_cents"]) for r in rows)
    if apply and ids:
        with db.session_scope() as conn:
            for chunk in _chunks(ids):
                marks = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE transactions SET amount_cents = -amount_cents WHERE id IN ({marks})",
                    tuple(chunk),
                )
    return {"candidates": len(ids), "flipped": len(ids) if apply else 0,
            "cents": cents, "applied": bool(apply)}


# ---------------------------------------------------------------- authorized_on
BACKFILL_PAGES = 20


def _plaid_authorized_dates(household_id: int) -> tuple[dict[str, str], list[str]]:
    """Read Plaid history from a fresh cursor into memory: ``{transaction_id: date}``.

    Read-only: the Item's stored cursor is never advanced and no page is written
    anywhere but memory, so a sync that runs at the same time is unaffected. An Item
    that cannot answer (login required, no accounts) is named in the second return.
    """
    from . import plaid

    found: dict[str, str] = {}
    problems: list[str] = []
    items = db.query_all(
        "SELECT id, institution_name, access_token_enc FROM plaid_items WHERE household_id = ?",
        (household_id,))
    for item in items:
        try:
            token = plaid.decrypt_token(item["access_token_enc"])
            cursor = None
            for _ in range(BACKFILL_PAGES):
                page = plaid.transactions_sync(token, cursor)
                for txn in page.get("added", []) + page.get("modified", []):
                    if txn.get("transaction_id") and txn.get("authorized_date"):
                        found[txn["transaction_id"]] = str(txn["authorized_date"])[:10]
                cursor = page.get("next_cursor") or cursor
                if not page.get("has_more"):
                    break
        except Exception as exc:  # noqa: BLE001 — one dead Item must not stop the rest
            problems.append(f"{item['institution_name'] or item['id']}: {type(exc).__name__}")
    return found, problems


def backfill_authorized_on(household_id: int, apply: bool = False,
                           dates: dict[str, str] | None = None) -> dict:
    """Fill `authorized_on` from Plaid's ``authorized_date``. Writes nothing else.

    Matched on the provider transaction id, only where Plaid actually reports an
    authorised date, and only when the stored value differs — so a second run writes
    nothing. Category, notes, splits, review state and transfer links are not in the
    statement, by construction.
    """
    problems: list[str] = []
    if dates is None:
        # A dry run still reads Plaid (read-only) so it can say how many rows it would
        # fill; nothing is written until `apply`.
        dates, problems = _plaid_authorized_dates(household_id)
    rows = _rows(
        """SELECT id, external_id, authorized_on FROM transactions
           WHERE household_id = ? AND external_id IS NOT NULL AND deleted_at IS NULL""",
        (household_id,),
    )
    matched = [r for r in rows if r["external_id"] in dates]
    todo = [r for r in matched if r["authorized_on"] != dates[r["external_id"]]]
    if apply and todo:
        with db.session_scope() as conn:
            for row in todo:
                # Only this column: no updated_at, no category, nothing else.
                conn.execute("UPDATE transactions SET authorized_on = ? WHERE id = ? AND household_id = ?",
                             (dates[row["external_id"]], row["id"], household_id))
    return {"plaid_dates": len(dates), "matched": len(matched), "to_write": len(todo),
            "written": len(todo) if apply else 0, "problems": problems,
            "applied": bool(apply)}


# ---------------------------------------------------------------- entry point
def run_all(household_id: int, apply: bool = False) -> dict:
    """Run every repair for one household. Safe to repeat: each step is idempotent."""
    return {
        "transfer_flags": repair_transfer_flags(household_id, apply),
        "transfer_pairs": repair_transfer_pairs(household_id, apply),
        "loan_payments": repair_loan_payments(household_id, apply),
        "split_parents": repair_split_parent_categories(household_id, apply),
        "liability_signs": repair_liability_signs(household_id, apply),
    }


def describe(result: dict) -> list[str]:
    """Human-readable lines for the CLI. Counts and sums only."""
    flags = result["transfer_flags"]
    pairs = result["transfer_pairs"]
    loans = result["loan_payments"]
    splits = result.get("split_parents") or {"candidates": 0, "cleared": 0}
    signs = result.get("liability_signs") or {"candidates": 0, "flipped": 0, "cents": 0}
    verb = "changed" if flags["applied"] else "to change"
    lines = [
        f"  transfer flags : {flags['cleared']} to clear, {flags['set']} to set"
        f"  ({money.format_money(flags['cents_now_spend'])} becomes spend) — {verb}",
        f"  transfer pairs : {pairs['pairs']} pair(s), {pairs['rows']} row(s);"
        f" unmatched {pairs['unmatched_before']} → {pairs['unmatched_after']}",
        f"  split parents  : {splits['candidates']} candidate(s),"
        f" {splits['cleared']} cleared",
        f"  liability signs: {signs['candidates']} payment(s) to flip to positive"
        f"  ({money.format_money(signs['cents'])} of debt reduction), {signs['flipped']} flipped",
    ]
    if loans["reason"]:
        lines.append(f"  loan payments  : none — {loans['reason']}")
    else:
        lines.append(f"  loan payments  : {loans['candidates']} candidate(s),"
                     f" {loans['reclassified']} reclassified")
    return lines


def _cli(argv: list[str] | None = None) -> int:
    """`python -m app.repair [--apply]` — the entry point both trees share.

    The server tree also wraps this as `banana repair`; the desktop product has no
    shell CLI, so the module is the one command that works everywhere.
    """
    import argparse

    from . import config

    parser = argparse.ArgumentParser(prog="python -m app.repair",
                                     description="One-off ledger repairs (dry run by default)")
    parser.add_argument("--apply", action="store_true", help="write the fixes")
    parser.add_argument("--authorized-on", action="store_true",
                        help="only backfill authorized_on from Plaid (read-only unless --apply)")
    args = parser.parse_args(argv)

    print(f"\n  The Banana Stand · repair\n  {config.DB_PATH}")
    print(f"  {'applying' if args.apply else 'dry run — nothing written'}\n")
    applied = db.migrate()
    if applied:
        print(f"  migrations applied: {', '.join(applied)}")
    households = db.query_all("SELECT id FROM households ORDER BY id")
    if not households:
        print("  no households")
        return 1
    for household in households:
        if args.authorized_on:
            back = backfill_authorized_on(household["id"], apply=args.apply)
            print(f"  authorized_on  : {back['plaid_dates']} dated provider row(s),"
                  f" {back['matched']} matched, {back['written']} written")
            for problem in back["problems"]:
                print(f"    (skipped {problem})")
            continue
        result = run_all(household["id"], apply=args.apply)
        for line in describe(result):
            print(line)
        print(f"  unmatched transfers now: {txns.unmatched_transfers(household['id'])}")
    if not args.apply:
        print("\n  Nothing was written. Re-run with --apply to fix these rows.")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by hand and by `banana repair`
    raise SystemExit(_cli())
