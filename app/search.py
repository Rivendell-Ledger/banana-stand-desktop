"""The command palette's server side: one capped, read-only search.

Nothing here writes. The endpoint is a GET so it can be debounced from every keystroke;
every query is scoped by household and capped, and the response carries only what the
palette draws (labels, hrefs, integer cents).
"""
from __future__ import annotations

from . import db, nav

MAX_Q = 60
CAP_TXN = 6
CAP_ACCOUNT = 5
CAP_CATEGORY = 5
CAP_PAGE = 6

ACTIONS: tuple[dict, ...] = (
    {"key": "add-transaction", "label": "Add transaction", "hint": "A new row in the ledger",
     "href": "/transactions?panel=new-txn", "icon": "plus"},
    {"key": "add-account", "label": "Add account", "hint": "Manual balance or a linked bank",
     "href": "/accounts/new", "icon": "plus"},
    {"key": "go-budget", "label": "Go to Budget", "hint": "This month's plan",
     "href": "/budget", "icon": "wallet"},
    {"key": "go-recurring", "label": "Review recurring", "hint": "Bills and income to confirm",
     "href": "/bills", "icon": "repeat"},
    {"key": "go-reports", "label": "Go to Reports", "hint": "Where the month went",
     "href": "/reports", "icon": "pie"},
    {"key": "new-rule", "label": "Create a rule", "hint": "Auto-categorise a merchant",
     "href": "/rules/new", "icon": "sliders"},
    {"key": "import-csv", "label": "Import a CSV", "hint": "Backfill from a card export",
     "href": "/import", "icon": "upload"},
    {"key": "import-monarch", "label": "Import from Monarch", "hint": "Bring the whole history over",
     "href": "/settings/data/import/monarch", "icon": "upload"},
    {"key": "toggle-privacy", "label": "Toggle privacy mode", "hint": "Hide every amount",
     "action": "privacy", "icon": "eye"},
    {"key": "toggle-theme", "label": "Toggle light / dark", "hint": "Applies to this account",
     "action": "theme", "icon": "moon"},
    {"key": "settings-display", "label": "Display settings", "hint": "Theme, density, privacy",
     "href": "/settings/display", "icon": "gear"},
)


def _like(term: str) -> str:
    """Escape LIKE wildcards so `%` in a merchant does not turn into a full scan."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def normalize(query: str | None) -> str:
    return " ".join((query or "").strip().split())[:MAX_Q]


def matches(text: str | None, term: str) -> bool:
    return term.lower() in (text or "").lower()


def pages_for(term: str, path: str, query: dict | None) -> list[dict]:
    rows = nav.palette_pages(path, query)
    if term:
        rows = [r for r in rows if matches(r["label"], term) or matches(r["detail"], term)]
    return rows[:CAP_PAGE]


def actions_for(term: str) -> list[dict]:
    """With no query the palette offers every action; typing filters and caps them."""
    rows = [dict(a) for a in ACTIONS]
    if term:
        rows = [r for r in rows if matches(r["label"], term) or matches(r["hint"], term)]
        return rows[:CAP_PAGE]
    return rows


def transactions_for(household_id: int, term: str) -> list[dict]:
    if not term:
        return []
    rows = db.query_all(
        """SELECT t.id, t.merchant, t.notes, t.amount_cents,
                  COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                  COALESCE(a.display_name, a.name) AS account_label
             FROM transactions t
             JOIN accounts a ON a.id = t.account_id
            WHERE t.household_id = ? AND t.deleted_at IS NULL
              AND (t.merchant LIKE ? ESCAPE '\\' OR t.notes LIKE ? ESCAPE '\\')
            ORDER BY COALESCE(t.authorized_on, t.posted_on) DESC, t.id DESC
            LIMIT ?""",
        (household_id, _like(term), _like(term), CAP_TXN),
    )
    return [
        {
            "kind": "transaction",
            "label": row["merchant"] or "No merchant",
            "detail": f"{row['account_label']} · {row['effective_on']}",
            "href": f"/transactions/{row['id']}",
            "amount_cents": int(row["amount_cents"]),
            "date": row["effective_on"],
        }
        for row in rows
    ]


def accounts_for(household_id: int, term: str) -> list[dict]:
    if not term:
        return []
    rows = db.query_all(
        """SELECT id, COALESCE(display_name, name) AS label, type, current_balance_cents
             FROM accounts
            WHERE household_id = ? AND archived_at IS NULL
              AND (name LIKE ? ESCAPE '\\' OR display_name LIKE ? ESCAPE '\\'
                   OR institution LIKE ? ESCAPE '\\')
            ORDER BY ABS(current_balance_cents) DESC
            LIMIT ?""",
        (household_id, _like(term), _like(term), _like(term), CAP_ACCOUNT),
    )
    return [
        {
            "kind": "account",
            "label": row["label"],
            "detail": (row["type"] or "").replace("_", " ").title(),
            "href": f"/accounts/{row['id']}",
            "amount_cents": int(row["current_balance_cents"] or 0),
        }
        for row in rows
    ]


def categories_for(household_id: int, term: str) -> list[dict]:
    if not term:
        return []
    rows = db.query_all(
        """SELECT id, name, group_name, kind FROM categories
            WHERE household_id = ? AND archived_at IS NULL AND name LIKE ? ESCAPE '\\'
            ORDER BY name LIMIT ?""",
        (household_id, _like(term), CAP_CATEGORY),
    )
    return [
        {
            "kind": "category",
            "label": row["name"],
            "detail": row["group_name"] or (row["kind"] or "expense").title(),
            "href": f"/categories/{row['id']}",
        }
        for row in rows
    ]


def search(household_id: int, term: str, path: str = "/", query: dict | None = None) -> dict:
    term = normalize(term)
    groups = [
        {"key": "actions", "label": "Actions", "items": actions_for(term)},
        {"key": "pages", "label": "Go to", "items": pages_for(term, path, query)},
        {"key": "transactions", "label": "Transactions", "items": transactions_for(household_id, term)},
        {"key": "accounts", "label": "Accounts", "items": accounts_for(household_id, term)},
        {"key": "categories", "label": "Categories", "items": categories_for(household_id, term)},
    ]
    groups = [group for group in groups if group["items"]]
    return {"query": term, "groups": groups,
            "count": sum(len(group["items"]) for group in groups)}


def total_for(household_id: int) -> int:
    """A small palette footer fact: how big the ledger is (no names, no amounts)."""
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM transactions WHERE household_id = ? AND deleted_at IS NULL",
        (household_id,),
    )
    return int(row["n"]) if row else 0
