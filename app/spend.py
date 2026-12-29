"""The one canonical definition of spend and income.

Every screen that prints a month total — Home's "This month" tile, the Reports
header and its breakdown, the Budget header, the ledger's Out/In boxes and its
Spending card, the CSV export and the alerts — reads its numbers from here.
Two pages that disagree are a bug in this module, not in the pages.

A row counts once, and only while it is live (``deleted_at IS NULL``), posted
(``is_pending = 0``), included (``excluded = 0``) and not a transfer. It is dated
by its **effective date** — ``COALESCE(authorized_on, posted_on)`` — because a
charge belongs to the day the household made it, not the day the bank settled it.
Every bucket, sort and date filter in the app reads `:data:`EFFECTIVE`; a page that
groups by ``posted_on`` instead is a bug here, not a choice there. A split
parent is never counted itself: each split line is. The category's kind decides
the side: income-kind rows are income, every other categorised row is spend. An
*uncategorised* row has no kind to go on, so it follows its sign — a deposit is
income, a charge is spend. A positive amount in an expense category is a refund,
so it reduces that category's spend instead of inflating income; a negative
amount in an income category reduces income. Nothing is clamped to zero: a
category that was net-credited in a month shows a credit.
"""
from __future__ import annotations

from . import db

# Everything a money aggregate needs to agree on. `deleted_at` is repeated in
# the callers' WHERE clauses too; keeping it here means a new caller cannot
# forget it.
# `hidden` is the transaction drawer's eye. It is mirrored into `excluded` by
# `txns.set_hidden`, so both columns agree — but reading both here means a row hidden by
# either spelling can never leak into a total.
LIVE = ("t.deleted_at IS NULL AND t.is_transfer = 0 AND t.excluded = 0"
        " AND t.is_pending = 0 AND COALESCE(t.hidden, 0) = 0")

# Account types whose balance is money you can actually spend this month.
LIQUID_TYPES = ("checking", "savings", "cash")

# The effective date: the day the household made the charge (Plaid's
# authorized_date) and, when the provider has none, the day it posted. Manual rows
# and CSV imports only ever have a posted date, so they read exactly as before.
# Every bucket, sort and date filter uses this expression — `t.` qualified because
# every caller aliases the table that way.
EFFECTIVE = "COALESCE(t.authorized_on, t.posted_on)"


def effective_on(row: dict) -> str:
    """The effective date of a row dict (from :func:`rows`), never empty."""
    return row.get("effective_on") or row.get("authorized_on") or row.get("posted_on") or ""



def _flow(where: str) -> str:
    """One row per counted transaction: parents without splits, else split lines.

    An uncategorised row has no kind, so it falls back to its sign: money in is
    income, money out is spend. That keeps an unreviewed deposit from turning the
    month's spend negative while the ledger is still being categorised.
    """
    return f"""
        SELECT t.id AS txn_id, t.posted_on AS posted_on, t.authorized_on AS authorized_on,
               COALESCE(t.authorized_on, t.posted_on) AS effective_on,
               t.amount_cents AS amount_cents,
               t.merchant AS merchant, t.account_id AS account_id,
               COALESCE(a.display_name, a.name) AS account_name, t.notes AS note,
               t.category_id AS category_id,
               COALESCE(c.kind,
                        CASE WHEN t.amount_cents > 0 THEN 'income' ELSE 'expense' END) AS kind,
               0 AS is_split
          FROM transactions t
          LEFT JOIN categories c ON c.id = t.category_id
          LEFT JOIN accounts a ON a.id = t.account_id
         WHERE {where}
           AND NOT EXISTS (SELECT 1 FROM transaction_splits s
                            WHERE s.transaction_id = t.id)
        UNION ALL
        SELECT t.id, t.posted_on, t.authorized_on,
               COALESCE(t.authorized_on, t.posted_on),
               s.amount_cents, t.merchant, t.account_id,
               COALESCE(a.display_name, a.name), COALESCE(s.note, t.notes),
               s.category_id,
               COALESCE(c.kind,
                        CASE WHEN s.amount_cents > 0 THEN 'income' ELSE 'expense' END),
               1
          FROM transaction_splits s
          JOIN transactions t ON t.id = s.transaction_id
          LEFT JOIN categories c ON c.id = s.category_id
          LEFT JOIN accounts a ON a.id = t.account_id
         WHERE {where}
    """


def rows(household_id: int, where: str | None = None, params: tuple = (),
         start: str | None = None, end: str | None = None) -> list[dict]:
    """Canonical rows for an arbitrary transaction predicate.

    `where` must reference ``t.`` and carry its own placeholders; passing only
    `start`/`end` is the common month case, and both bounds are effective dates.
    """
    if where is None:
        where = f"t.household_id = ? AND {EFFECTIVE} BETWEEN ? AND ?"
        params = (household_id, start, end)
    sql = _flow(f"({where}) AND {LIVE}")
    # The predicate is interpolated twice (parents, then split lines), so its
    # placeholders repeat in the same order.
    return [dict(r) for r in db.query_all(sql, tuple(params) * 2)]


def between(household_id: int, start: str, end: str) -> list[dict]:
    return rows(household_id, start=start, end=end)


def totals_from_rows(flow: list[dict]) -> dict:
    income = sum(int(r["amount_cents"]) for r in flow if r["kind"] == "income")
    expense = -sum(int(r["amount_cents"]) for r in flow if r["kind"] != "income")
    return {
        "income_cents": income,
        "expense_cents": expense,
        "net_cents": income - expense,
        "income_count": sum(1 for r in flow if r["kind"] == "income"),
        "expense_count": sum(1 for r in flow if r["kind"] != "income"),
        "count": len(flow),
    }


def totals(household_id: int, start: str, end: str) -> dict:
    return totals_from_rows(between(household_id, start, end))


def category_totals(household_id: int, start: str, end: str,
                    mode: str = "expense") -> dict:
    """``{category_id: {cents, count}}`` for one side, net of refunds.

    ``category_id`` is None for uncategorised spend, which the report labels
    "Uncategorized" so the rows still add up to the header.
    """
    income = mode == "income"
    out: dict = {}
    for row in between(household_id, start, end):
        if (row["kind"] == "income") != income:
            continue
        bucket = out.setdefault(row["category_id"], {"cents": 0, "count": 0})
        cents = int(row["amount_cents"])
        bucket["cents"] += cents if income else -cents
        bucket["count"] += 1
    return out


def merchant_totals(household_id: int, start: str, end: str,
                    mode: str = "expense") -> dict:
    """``{key: {name, cents, count}}`` for one side, on the same rows as the header."""
    income = mode == "income"
    out: dict = {}
    for row in between(household_id, start, end):
        if (row["kind"] == "income") != income:
            continue
        name = (row["merchant"] or "").strip() or "No merchant"
        key = name.lower()
        bucket = out.setdefault(key, {"name": name, "cents": 0, "count": 0})
        cents = int(row["amount_cents"])
        bucket["cents"] += cents if income else -cents
        bucket["count"] += 1
    return out


def monthly_totals(household_id: int, start: str, end: str) -> dict[str, dict]:
    """Totals keyed by ``YYYY-MM`` over a range, for the trend chart."""
    out: dict[str, dict] = {}
    for row in between(household_id, start, end):
        key = (row["effective_on"] or "")[:7]
        bucket = out.setdefault(key, {"income_cents": 0, "expense_cents": 0,
                                      "net_cents": 0, "count": 0})
        cents = int(row["amount_cents"])
        if row["kind"] == "income":
            bucket["income_cents"] += cents
        else:
            bucket["expense_cents"] -= cents
        bucket["count"] += 1
    for bucket in out.values():
        bucket["net_cents"] = bucket["income_cents"] - bucket["expense_cents"]
    return out


def spent_by_month(household_id: int) -> dict[tuple[str, int], int]:
    """``{(month, category_id): cents}`` for every expense-side category, net of refunds.

    No clamping: a category that took in more than it spent carries a credit,
    which is what the ledger says happened.
    """
    out: dict[tuple[str, int], int] = {}
    for row in rows(household_id, where="t.household_id = ?", params=(household_id,)):
        if row["kind"] == "income" or row["category_id"] is None:
            continue
        key = ((row["effective_on"] or "")[:7], row["category_id"])
        out[key] = out.get(key, 0) - int(row["amount_cents"])
    return out


def cash_on_hand(household_id: int) -> dict:
    """Liquid cash minus the debts flagged as spendable, for safe-to-spend and forecast.

    Only real cash accounts count: a brokerage, a retirement account or Bitcoin
    is not money you can pay this month's rent with, however much it is worth.
    A liability flagged ``include_in_budget`` is subtracted — a card's owed
    balance is money already spoken for.
    """
    marks = ",".join("?" for _ in LIQUID_TYPES)
    row = db.query_one(
        f"""SELECT COALESCE(SUM(CASE WHEN type IN ({marks}) AND include_in_budget = 1
                                    THEN current_balance_cents ELSE 0 END), 0) AS liquid,
                   COALESCE(SUM(CASE WHEN type IN
                                    ('credit_card','loan','mortgage','other_liability')
                                    AND include_in_budget = 1
                                    THEN current_balance_cents ELSE 0 END), 0) AS owed
              FROM accounts
             WHERE household_id = ? AND archived_at IS NULL""",
        tuple(LIQUID_TYPES) + (household_id,),
    )
    liquid, owed = int(row["liquid"]), int(row["owed"])
    return {"liquid_cents": liquid, "owed_cents": owed, "cash_cents": liquid - owed}
