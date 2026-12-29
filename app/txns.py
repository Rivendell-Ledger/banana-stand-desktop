"""Transactions: filtering, editing, splits, tags, soft delete and undo."""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Iterable

from . import db, money, spend

PER_PAGE = 50
MAX_PER_PAGE = 200

SYSTEM_CATEGORIES = (
    ("Uncategorized", "expense"),
    ("Income", "income"),
    ("Transfer", "transfer"),
)


# ---------------------------------------------------------------- categories
def ensure_system_categories(household_id: int) -> dict[str, int]:
    """Make sure the three system categories exist; return name -> id."""
    existing = {
        r["name"]: r["id"]
        for r in db.query_all(
            "SELECT id, name FROM categories WHERE household_id = ? AND is_system = 1",
            (household_id,),
        )
    }
    now = db.utcnow()
    for name, kind in SYSTEM_CATEGORIES:
        if name not in existing:
            with db.session_scope() as conn:
                cur = conn.execute(
                    "INSERT INTO categories(household_id, name, kind, is_system, created_at)"
                    " VALUES (?,?,?,1,?)",
                    (household_id, name, kind, now),
                )
                existing[name] = cur.lastrowid
    return existing


def categories_in_use(household_id: int) -> list[dict]:
    """Categories that actually hold at least one live transaction — the filter list."""
    return [dict(r) for r in db.query_all(
        """SELECT c.id, c.name FROM categories c
           WHERE c.household_id = ?
             AND EXISTS (SELECT 1 FROM transactions t
                         WHERE t.category_id = c.id AND t.deleted_at IS NULL)
           ORDER BY c.name COLLATE NOCASE""",
        (household_id,))]


def list_categories(household_id: int) -> list[dict]:
    rows = db.query_all(
        """SELECT c.*, (SELECT COUNT(*) FROM transactions t
                          WHERE t.category_id = c.id AND t.deleted_at IS NULL) AS used
           FROM categories c WHERE c.household_id = ?
           ORDER BY c.kind, c.is_system DESC, c.name COLLATE NOCASE""",
        (household_id,),
    )
    return [dict(r) for r in rows]


def category_map(household_id: int) -> dict[int, dict]:
    return {c["id"]: c for c in list_categories(household_id)}


# ---------------------------------------------------------------- search
def fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 prefix query. Quotes every token."""
    tokens = re.findall(r"[0-9A-Za-z_]+", text or "")
    return " ".join(f'"{t}"*' for t in tokens[:8])


# ---------------------------------------------------------------- list
def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _ids(value: Any) -> list[int]:
    """A comma list of ids, or one id. Blank/garbage entries are ignored."""
    out: list[int] = []
    for part in str(value or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) not in out:
            out.append(int(part))
    return out


def _marks(values: list) -> str:
    return ",".join("?" for _ in values)


def _where(household_id: int, f: dict[str, Any]) -> tuple[str, list[Any]]:
    """The one list predicate: old single-value params and the new multi-select ones.

    Every caller (the list, the summary, the chart, the CSV export) shares it, so a
    filter cannot mean one thing on the page and another in the totals.
    """
    clauses = ["t.household_id = ?", "t.deleted_at IS NULL"]
    params: list[Any] = [household_id]

    account_ids = _ids(f.get("account_id"))
    if account_ids:
        clauses.append(f"t.account_id IN ({_marks(account_ids)})")
        params.extend(account_ids)
    category_ids = _ids(f.get("category_id"))
    if f.get("uncategorized") == "1":
        # The Dashboard's tray needs one filter that means exactly what the count means:
        # a row with no category at all, or the system "Uncategorized" every bank row
        # lands on. `category_id=none` only covers the first, so it is not the same queue.
        clauses.append(
            "(t.category_id IS NULL OR t.category_id IN"
            " (SELECT c2.id FROM categories c2 WHERE c2.household_id = t.household_id"
            " AND c2.name = 'Uncategorized'))")
    elif f.get("category_id") == "none":
        clauses.append("t.category_id IS NULL AND NOT EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = t.id)")
    elif category_ids:
        marks = _marks(category_ids)
        clauses.append(
            f"(t.category_id IN ({marks}) OR EXISTS (SELECT 1 FROM transaction_splits s"
            f" WHERE s.transaction_id = t.id AND s.category_id IN ({marks})))"
        )
        params.extend(category_ids * 2)
    tag_names = [t.strip() for t in str(f.get("tags") or "").split(",") if t.strip()]
    if f.get("tag"):
        tag_names.append(f["tag"])
    if tag_names:
        tag_names = list(dict.fromkeys(tag_names))
        marks = _marks(tag_names)
        clauses.append(
            "EXISTS (SELECT 1 FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id"
            f" WHERE tt.transaction_id = t.id AND g.household_id = ? AND g.name IN ({marks}))"
        )
        params.append(household_id)
        params.extend(tag_names)
    if f.get("from"):
        clauses.append(f"{spend.EFFECTIVE} >= ?")
        params.append(f["from"])
    if f.get("to"):
        clauses.append(f"{spend.EFFECTIVE} <= ?")
        params.append(f["to"])
    if f.get("pending") in ("0", "1"):
        clauses.append("t.is_pending = ?")
        params.append(int(f["pending"]))
    if f.get("kind") == "income":
        clauses.append("t.amount_cents > 0 AND t.is_transfer = 0")
    elif f.get("kind") == "expense":
        clauses.append("t.amount_cents < 0 AND t.is_transfer = 0")
    elif f.get("kind") == "transfer":
        clauses.append("t.is_transfer = 1")
    merchant_names = [m.strip() for m in str(f.get("merchants") or "").split(",") if m.strip()]
    if f.get("merchant"):
        merchant_names.append(f["merchant"])
    if merchant_names:
        merchant_names = list(dict.fromkeys(merchant_names))
        marks = _marks(merchant_names)
        clauses.append(
            f"lower(COALESCE(NULLIF(TRIM(t.merchant), ''), 'No merchant')) IN ({marks})"
        )
        params.extend(name.lower() for name in merchant_names)
    owner_ids = _ids(f.get("owner"))
    if owner_ids:
        clauses.append(f"COALESCE(t.owner_person, 0) IN ({_marks(owner_ids)})")
        params.extend(owner_ids)
    minimum = money.parse_money(f.get("amount_min")) if f.get("amount_min") else None
    if minimum is not None:
        clauses.append("ABS(t.amount_cents) >= ?")
        params.append(abs(int(minimum)))
    maximum = money.parse_money(f.get("amount_max")) if f.get("amount_max") else None
    if maximum is not None:
        clauses.append("ABS(t.amount_cents) <= ?")
        params.append(abs(int(maximum)))
    if f.get("needs_review") == "1":
        clauses.append("(COALESCE(t.needs_review, 0) = 1 OR t.is_pending = 1)")
    if f.get("reviewed") in ("0", "1"):
        if f["reviewed"] == "1":
            clauses.append("t.reviewed_at IS NOT NULL")
        else:
            clauses.append("t.reviewed_at IS NULL")
    if f.get("notes") == "1":
        clauses.append("COALESCE(TRIM(t.notes), '') <> ''")
    if f.get("attachments") == "1":
        clauses.append("EXISTS (SELECT 1 FROM attachments at WHERE at.transaction_id = t.id)")
    if f.get("split") == "1":
        clauses.append("EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = t.id)")
    if f.get("recurring") == "1":
        clauses.append("EXISTS (SELECT 1 FROM merchants m WHERE m.id = t.merchant_id AND m.recurring = 1)")
    # The eye: hidden rows stay in the ledger but out of the money. `excluded` is the
    # older spelling of the same intent, and the Hidden tab shows both.
    if f.get("hidden") == "1":
        clauses.append("(t.hidden = 1 OR t.excluded = 1)")
    else:
        # The default view never shows a row the eye removed. `hidden=0` is the same
        # thing said out loud, so both spellings mean one predicate.
        clauses.append("COALESCE(t.hidden, 0) = 0")
    group_id = _as_int(f.get("group_id"))
    if group_id is not None:
        # A group is a category plus every category under it, two levels deep at most.
        tree, frontier = {group_id}, [group_id]
        while frontier:
            marks = ",".join("?" for _ in frontier)
            kids = db.query_all(
                f"SELECT id FROM categories WHERE household_id = ? AND parent_id IN ({marks})",
                tuple([household_id] + frontier),
            )
            frontier = [k["id"] for k in kids if k["id"] not in tree]
            tree.update(frontier)
        marks = ",".join("?" for _ in tree)
        clauses.append(
            f"(t.category_id IN ({marks}) OR EXISTS (SELECT 1 FROM transaction_splits s"
            f" WHERE s.transaction_id = t.id AND s.category_id IN ({marks})))"
        )
        params.extend(sorted(tree) * 2)
    if f.get("q"):
        query = str(f["q"]).strip()
        # Merchant, description and notes are the FTS index; an amount is matched on the
        # cents so typing 12.50 in the search box finds the charge.
        text = "t.id IN (SELECT rowid FROM transactions_fts WHERE transactions_fts MATCH ?)"
        params.append(fts_query(query))
        cents = money.parse_money(query)
        if cents:
            text += " OR t.amount_cents IN (?, ?)"
            params.extend([int(cents), -int(cents)])
        clauses.append(f"({text})")
    return " AND ".join(clauses), params


SORT_SQL = {
    "date": spend.EFFECTIVE,
    "amount": "t.amount_cents",
    "merchant": "t.merchant COLLATE NOCASE",
    "category": "COALESCE(c.name, '') COLLATE NOCASE",
}


def list_transactions(
    household_id: int, filters: dict[str, Any] | None = None, page: int = 0,
    per_page: int = PER_PAGE, sort: str = "date", direction: str = "desc",
) -> dict[str, Any]:
    f = filters or {}
    where, params = _where(household_id, f)
    per_page = max(1, min(int(per_page or PER_PAGE), MAX_PER_PAGE))
    offset = max(0, page) * per_page
    order = SORT_SQL.get(sort, spend.EFFECTIVE)
    way = "ASC" if str(direction).lower() == "asc" else "DESC"

    total_row = db.query_one(f"SELECT COUNT(*) AS n, COALESCE(SUM(t.amount_cents), 0) AS total FROM transactions t WHERE {where}", tuple(params))
    rows = db.query_all(
        f"""SELECT t.*, COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                   COALESCE(a.display_name, a.name) AS account_name, a.type AS account_type,
                   COALESCE(m.name, t.merchant) AS merchant_name,
                   c.name AS category_name, c.kind AS category_kind, c.group_name AS category_group,
                   (SELECT COUNT(*) FROM transaction_splits s WHERE s.transaction_id = t.id) AS split_count,
                   (SELECT COALESCE(SUM(s.amount_cents), 0) FROM transaction_splits s WHERE s.transaction_id = t.id) AS split_total,
                   (SELECT COUNT(*) FROM attachments at WHERE at.transaction_id = t.id) AS attachment_count,
                   (SELECT GROUP_CONCAT(g.name, ', ') FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id
                     WHERE tt.transaction_id = t.id ORDER BY g.name) AS tag_list
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            LEFT JOIN categories c ON c.id = t.category_id
            LEFT JOIN merchants m ON m.id = t.merchant_id
            WHERE {where}
            ORDER BY {order} {way}, t.id {way}
            LIMIT ? OFFSET ?""",
        tuple(params + [per_page, offset]),
    )
    items = []
    for r in rows:
        d = dict(r)
        d["tags"] = [x for x in (d.get("tag_list") or "").split(", ") if x]
        items.append(d)
    return {
        "rows": items,
        "total": total_row["n"],
        "total_cents": total_row["total"],
        "page": page,
        "per_page": per_page,
        "pages": max(1, (total_row["n"] + per_page - 1) // per_page),
    }


def get_transaction(household_id: int, txn_id: int) -> dict | None:
    row = db.query_one(
        """SELECT t.*, COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                  COALESCE(a.display_name, a.name) AS account_name, a.type AS account_type,
                  COALESCE(m.name, t.merchant) AS merchant_name,
                  c.name AS category_name, c.kind AS category_kind, c.group_name AS category_group
           FROM transactions t
           JOIN accounts a ON a.id = t.account_id
           LEFT JOIN categories c ON c.id = t.category_id
           LEFT JOIN merchants m ON m.id = t.merchant_id
           WHERE t.id = ? AND t.household_id = ?""",
        (txn_id, household_id),
    )
    if row is None:
        return None
    d = dict(row)
    d["tag_rows"] = [dict(r) for r in db.query_all(
        "SELECT g.id, g.name, g.color FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id"
        " WHERE tt.transaction_id = ? ORDER BY g.name", (txn_id,))]
    d["tags"] = [r["name"] for r in d["tag_rows"]]
    d["merchant_txn_count"] = int((db.query_one(
        "SELECT COUNT(*) AS n FROM transactions WHERE household_id = ? AND deleted_at IS NULL"
        " AND lower(COALESCE(NULLIF(TRIM(merchant), ''), 'No merchant')) = lower(?)",
        (household_id, d.get("merchant_name") or d["merchant"])) or {"n": 0})["n"])
    d["splits"] = [
        dict(r)
        for r in db.query_all(
            """SELECT s.*, c.name AS category_name FROM transaction_splits s
               LEFT JOIN categories c ON c.id = s.category_id
               WHERE s.transaction_id = ? ORDER BY s.id""",
            (txn_id,),
        )
    ]
    return d


# ---------------------------------------------------------------- write
def _normalized(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9&'\s]", " ", (name or "").lower()).split())[:80]


def create(
    household_id: int,
    account_id: int,
    posted_on: str,
    amount_cents: int,
    merchant: str,
    category_id: int | None = None,
    notes: str | None = None,
    is_pending: bool = False,
) -> int:
    cats = ensure_system_categories(household_id)
    # Manual money in defaults to the Income category, not "Uncategorized": an
    # unreviewed deposit filed under an expense-kind bucket reads as a refund and
    # would silently reduce the month's spend.
    if not category_id:
        category_id = cats["Income"] if int(amount_cents) > 0 else cats["Uncategorized"]
    now = db.utcnow()
    with db.session_scope() as conn:
        merchant_id = conn.execute(
            "SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
            (household_id, _normalized(merchant))).fetchone()
        cur = conn.execute(
            """INSERT INTO transactions(household_id, account_id, posted_on, amount_cents, merchant,
                   merchant_id, notes, category_id, is_pending, reviewed_at, reviewed_by,
                   created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (household_id, account_id, posted_on, amount_cents, merchant.strip(),
             merchant_id["id"] if merchant_id else None,
             (notes or "").strip() or None, category_id or cats["Uncategorized"],
             1 if is_pending else 0, None if is_pending else now, None, now, now),
        )
        txn_id = cur.lastrowid
        if is_transfer_category(household_id, category_id):
            conn.execute("UPDATE transactions SET is_transfer = 1 WHERE id = ?", (txn_id,))
    # The other leg may already be in the ledger; link the pair while we know the row.
    if is_transfer_category(household_id, category_id):
        pair_transfers(household_id, txn_id)
    return txn_id


EDITABLE = {"merchant", "notes", "posted_on", "amount_cents", "category_id", "is_pending",
            "excluded", "is_transfer", "needs_review_by", "owner_person"}

# How far apart two legs of one transfer may post, in days.
PAIR_WINDOW_DAYS = 3


def is_transfer_category(household_id: int, category_id: int | None) -> bool:
    """True when the category is one of the Transfer-kind ones."""
    if not category_id:
        return False
    row = db.query_one("SELECT kind FROM categories WHERE id = ? AND household_id = ?",
                       (category_id, household_id))
    return bool(row and row["kind"] == "transfer")


def category_owned(household_id: int, category_id) -> bool:
    """A category id is only usable by the household that owns it."""
    try:
        cid = int(category_id)
    except (TypeError, ValueError):
        return False
    return db.query_one("SELECT 1 FROM categories WHERE id = ? AND household_id = ?",
                        (cid, household_id)) is not None


def has_splits(txn_id: int) -> bool:
    return db.query_one("SELECT 1 FROM transaction_splits WHERE transaction_id = ?", (txn_id,)) is not None


def update_field(household_id: int, txn_id: int, field: str, value: Any) -> bool:
    if field not in EDITABLE:
        return False
    if field == "amount_cents":
        try:
            value = int(value)
        except (TypeError, ValueError):
            return False
        # A $0.00 ledger row is noise, never a fact.
        if value == 0:
            return False
        # Splits must add up to the parent; changing the parent alone leaves the two
        # disagreeing forever, so the lines have to be re-saved instead.
        if has_splits(txn_id):
            return False
    if field == "category_id" and value not in (None, "") and not category_owned(household_id, value):
        return False
    db.execute(
        f"UPDATE transactions SET {field} = ?, updated_at = ? WHERE id = ? AND household_id = ?",
        (value, db.utcnow(), txn_id, household_id),
    )
    # The flag follows the category in both directions: filing a row under a Transfer
    # category declares it a transfer, moving it back to an expense category ends that.
    # Only ever setting 1 silently removed money from every report.
    if field == "category_id" and value not in (None, ""):
        db.execute("UPDATE transactions SET is_transfer = ? WHERE id = ? AND household_id = ?",
                   (1 if is_transfer_category(household_id, value) else 0, txn_id, household_id))
        if is_transfer_category(household_id, value):
            pair_transfers(household_id, txn_id)
    return True


def set_reviewed(household_id: int, txn_id: int, reviewed: bool, user_id: int | None = None) -> bool:
    """Mark reviewed: clears pending, stamps who and when. Un-review clears the stamp."""
    if reviewed:
        db.execute(
            "UPDATE transactions SET reviewed_at = ?, reviewed_by = ?, needs_review = 0,"
            " is_pending = 0, updated_at = ? WHERE id = ? AND household_id = ?",
            (db.utcnow(), user_id, db.utcnow(), txn_id, household_id))
    else:
        db.execute(
            "UPDATE transactions SET reviewed_at = NULL, reviewed_by = NULL, needs_review = 1,"
            " updated_at = ? WHERE id = ? AND household_id = ?", (db.utcnow(), txn_id, household_id))
    return True


def set_hidden(household_id: int, txn_id: int, hidden: bool) -> bool:
    """The eye. `excluded` is the column every money query already reads, so both move
    together — one rule, no second definition of hidden."""
    flag = 1 if hidden else 0
    db.execute(
        "UPDATE transactions SET hidden = ?, excluded = ?, updated_at = ?"
        " WHERE id = ? AND household_id = ?", (flag, flag, db.utcnow(), txn_id, household_id))
    return True


def duplicate(household_id: int, txn_id: int) -> int | None:
    """Copy a row as a new manual transaction on the same day, reviewed."""
    row = get_transaction(household_id, txn_id)
    if row is None:
        return None
    now = db.utcnow()
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO transactions(household_id, account_id, posted_on, authorized_on, amount_cents,"
            " merchant, merchant_id, notes, category_id, category_source, is_pending, owner_person,"
            " reviewed_at, reviewed_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,'manual',0,?,?,?,?,?)",
            (household_id, row["account_id"], row["posted_on"], row["authorized_on"],
             row["amount_cents"], row["merchant"], row.get("merchant_id"), row.get("notes"),
             row.get("category_id"), row.get("owner_person") or 0, now, now, now, now))
        return int(cur.lastrowid)


def soft_delete(household_id: int, txn_id: int) -> bool:
    db.execute(
        "UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE id = ? AND household_id = ? AND deleted_at IS NULL",
        (db.utcnow(), db.utcnow(), txn_id, household_id),
    )
    return True


def restore(household_id: int, txn_id: int) -> bool:
    db.execute(
        "UPDATE transactions SET deleted_at = NULL, updated_at = ? WHERE id = ? AND household_id = ?",
        (db.utcnow(), txn_id, household_id),
    )
    return True


def restore_many(household_id: int, ids: Iterable[int]) -> int:
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    with db.session_scope() as conn:
        cur = conn.execute(
            f"UPDATE transactions SET deleted_at = NULL, updated_at = ? WHERE household_id = ? AND id IN ({marks})",
            tuple([db.utcnow(), household_id] + ids),
        )
        return cur.rowcount


def list_deleted(household_id: int) -> list[dict]:
    rows = db.query_all(
        """SELECT t.*, COALESCE(t.authorized_on, t.posted_on) AS effective_on,
                  COALESCE(a.display_name, a.name) AS account_name
           FROM transactions t
           JOIN accounts a ON a.id = t.account_id
           WHERE t.household_id = ? AND t.deleted_at IS NOT NULL
           ORDER BY t.deleted_at DESC LIMIT 200""",
        (household_id,),
    )
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- transfer pairing
def _peer_candidates(household_id: int, row: dict, window_days: int = PAIR_WINDOW_DAYS) -> list[dict]:
    """Transfer rows that could be the other leg of `row`.

    Same magnitude, opposite sign, a different account, posted within the window. Both
    legs must already be flagged transfers: pairing a transfer with an ordinary purchase
    would hide that purchase from every report.
    """
    rows = db.query_all(
        """SELECT id, account_id, amount_cents,
                  COALESCE(authorized_on, posted_on) AS effective_on
           FROM transactions
           WHERE household_id = ? AND deleted_at IS NULL AND is_transfer = 1
             AND transfer_peer_id IS NULL AND id <> ? AND account_id <> ?
             AND amount_cents = ?
             AND COALESCE(authorized_on, posted_on) BETWEEN date(?, ?) AND date(?, ?)""",
        (household_id, row["id"], row["account_id"], -int(row["amount_cents"]),
         row["effective_on"], f"-{int(window_days)} day", row["effective_on"],
         f"+{int(window_days)} day"),
    )
    return [dict(r) for r in rows]


def pair_transfers(household_id: int, txn_id: int | None,
                   window_days: int = PAIR_WINDOW_DAYS) -> int | None:
    """Link a transfer to its opposite leg when exactly one candidate exists.

    Unambiguous 1:1 only, checked from both sides. Two candidates means two payments of
    the same size in the same week — a guess there would be worse than no pair.
    Returns the peer id, or None.
    """
    if not txn_id:
        return None
    row = db.query_one(
        "SELECT id, account_id, amount_cents, transfer_peer_id, is_transfer,"
        " COALESCE(authorized_on, posted_on) AS effective_on"
        " FROM transactions WHERE id = ? AND household_id = ? AND deleted_at IS NULL",
        (int(txn_id), household_id),
    )
    if row is None or not row["is_transfer"] or row["transfer_peer_id"]:
        return row["transfer_peer_id"] if row else None
    candidates = _peer_candidates(household_id, dict(row), window_days)
    if len(candidates) != 1:
        return None
    peer = candidates[0]
    back = _peer_candidates(household_id, peer, window_days)
    if len(back) != 1 or back[0]["id"] != row["id"]:
        return None
    now = db.utcnow()
    with db.session_scope() as conn:
        conn.execute("UPDATE transactions SET transfer_peer_id = ?, updated_at = ? WHERE id = ?",
                     (peer["id"], now, row["id"]))
        conn.execute("UPDATE transactions SET transfer_peer_id = ?, updated_at = ? WHERE id = ?",
                     (row["id"], now, peer["id"]))
    return peer["id"]


def unmatched_transfers(household_id: int) -> int:
    """Live transfers with no opposite leg in the ledger — a one-sided money movement."""
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM transactions WHERE household_id = ? AND deleted_at IS NULL"
        " AND is_transfer = 1 AND transfer_peer_id IS NULL",
        (household_id,),
    )
    return int(row["n"]) if row else 0


def link_unmatched_transfers(household_id: int, window_days: int = PAIR_WINDOW_DAYS) -> int:
    """Pair every unpaired transfer that has one unambiguous counterpart. Idempotent.

    Returns the number of pairs written (two rows each), not the number of rows walked:
    the second leg of a pair is already linked when the loop reaches it.
    """
    rows = db.query_all(
        "SELECT id FROM transactions WHERE household_id = ? AND deleted_at IS NULL"
        " AND is_transfer = 1 AND transfer_peer_id IS NULL"
        " ORDER BY COALESCE(authorized_on, posted_on), id",
        (household_id,),
    )
    pairs = 0
    paired_ids: set[int] = set()
    for row in rows:
        if row["id"] in paired_ids:
            continue
        peer = pair_transfers(household_id, row["id"], window_days)
        if peer:
            paired_ids.update({row["id"], peer})
            pairs += 1
    return pairs


# ---------------------------------------------------------------- tags
def set_tags(household_id: int, txn_id: int, names: Iterable[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in names:
        name = re.sub(r"\s+", " ", (raw or "").strip())[:40]
        if name and name.lower() not in {c.lower() for c in cleaned}:
            cleaned.append(name)
    now = db.utcnow()
    with db.session_scope() as conn:
        conn.execute("DELETE FROM transaction_tags WHERE transaction_id = ?", (txn_id,))
        for name in cleaned:
            row = conn.execute(
                "SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE", (household_id, name)
            ).fetchone()
            tag_id = row["id"] if row else conn.execute(
                "INSERT INTO tags(household_id, name) VALUES (?,?)", (household_id, name)
            ).lastrowid
            conn.execute(
                "INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)", (txn_id, tag_id)
            )
        conn.execute("DELETE FROM tags WHERE household_id = ? AND id NOT IN (SELECT tag_id FROM transaction_tags)", (household_id,))
    return cleaned


def list_tags(household_id: int) -> list[dict]:
    rows = db.query_all(
        """SELECT g.name, COUNT(tt.transaction_id) AS n FROM tags g
           LEFT JOIN transaction_tags tt ON tt.tag_id = g.id
           WHERE g.household_id = ? GROUP BY g.id ORDER BY n DESC, g.name""",
        (household_id,),
    )
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- splits
class SplitError(ValueError):
    pass


def set_splits(household_id: int, txn_id: int, rows: list[dict]) -> int:
    """Replace splits. Rows: {amount_cents, category_id, note}. Sum must equal the parent."""
    txn = get_transaction(household_id, txn_id)
    if txn is None:
        raise SplitError("No such transaction.")
    clean = []
    for r in rows:
        if not r.get("category_id"):
            raise SplitError("Every split needs a category.")
        if not category_owned(household_id, r["category_id"]):
            raise SplitError("That category is not available.")
        if not r.get("amount_cents"):
            raise SplitError("Every split needs an amount.")
        clean.append((int(r["category_id"]), int(r["amount_cents"]), (r.get("note") or "").strip() or None))
    if len(clean) < 2:
        raise SplitError("A split needs at least two lines.")
    if sum(c[1] for c in clean) != txn["amount_cents"]:
        raise SplitError("Splits must add up to the transaction amount.")
    with db.session_scope() as conn:
        conn.execute("DELETE FROM transaction_splits WHERE transaction_id = ?", (txn_id,))
        for cat, cents, note in clean:
            conn.execute(
                "INSERT INTO transaction_splits(transaction_id, category_id, amount_cents, note) VALUES (?,?,?,?)",
                (txn_id, cat, cents, note),
            )
        conn.execute("UPDATE transactions SET category_id = NULL, updated_at = ? WHERE id = ?", (db.utcnow(), txn_id))
    return len(clean)


def clear_splits(household_id: int, txn_id: int, category_id: int | None) -> None:
    cats = ensure_system_categories(household_id)
    with db.session_scope() as conn:
        conn.execute("DELETE FROM transaction_splits WHERE transaction_id = ?", (txn_id,))
        conn.execute(
            "UPDATE transactions SET category_id = ?, updated_at = ? WHERE id = ? AND household_id = ?",
            (category_id or cats["Uncategorized"], db.utcnow(), txn_id, household_id),
        )


# ---------------------------------------------------------------- bulk
BULK_ACTIONS = {"category", "tag", "tag_add", "tag_remove", "merchant", "reviewed", "unreviewed",
                "hide", "unhide", "transfer", "untransfer", "exclude", "include", "delete",
                "restore", "pending", "posted"}


def bulk(household_id: int, ids: Iterable[int], action: str, value: str | None = None) -> int:
    """Apply one action to many rows. Returns the number of rows actually changed."""
    ids = [int(i) for i in ids]
    if not ids or action not in BULK_ACTIONS:
        return 0
    marks = ",".join("?" for _ in ids)
    now = db.utcnow()
    changed = 0
    with db.session_scope() as conn:
        if action == "category":
            if not value or not category_owned(household_id, value):
                return 0
            # A split parent takes its category from its lines; filing it again would
            # count the same charge in two places at once.
            cur = conn.execute(
                f"""UPDATE transactions SET category_id = ?, category_source = 'manual',
                        is_transfer = ?, updated_at = ?
                    WHERE household_id = ? AND id IN ({marks})
                      AND NOT EXISTS (SELECT 1 FROM transaction_splits s
                                      WHERE s.transaction_id = transactions.id)""",
                tuple([int(value), 1 if is_transfer_category(household_id, int(value)) else 0, now,
                       household_id] + ids),
            )
            changed = cur.rowcount
        elif action == "tag":
            for name in [v.strip() for v in (value or "").split(",") if v.strip()][:5]:
                row = conn.execute(
                    "SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE", (household_id, name)
                ).fetchone()
                tag_id = row["id"] if row else conn.execute(
                    "INSERT INTO tags(household_id, name) VALUES (?,?)", (household_id, name)
                ).lastrowid
                for txn_id in ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)", (txn_id, tag_id)
                    )
            changed = conn.execute(
                f"SELECT COUNT(*) FROM transactions WHERE household_id = ? AND id IN ({marks})",
                tuple([household_id] + ids),
            ).fetchone()[0]
        elif action in {"tag_add", "tag_remove"}:
            names = [v.strip() for v in (value or "").split(",") if v.strip()][:5]
            for name in names:
                row = conn.execute(
                    "SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE",
                    (household_id, name)).fetchone()
                tag_id = row["id"] if row else conn.execute(
                    "INSERT INTO tags(household_id, name) VALUES (?,?)", (household_id, name)).lastrowid
                for txn_id in ids:
                    if action == "tag_add":
                        conn.execute(
                            "INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
                            (txn_id, tag_id))
                    else:
                        conn.execute(
                            "DELETE FROM transaction_tags WHERE transaction_id = ? AND tag_id = ?",
                            (txn_id, tag_id))
            changed = conn.execute(
                f"SELECT COUNT(*) FROM transactions WHERE household_id = ? AND id IN ({marks})",
                tuple([household_id] + ids)).fetchone()[0]
        elif action == "merchant":
            # A rename never touches money: the amount column is not in this statement.
            clean = (value or "").strip()[:120]
            if not clean:
                return 0
            merchant_id = conn.execute(
                "SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                (household_id, _normalized(clean))).fetchone()
            if merchant_id is None:
                merchant_id = conn.execute(
                    "INSERT INTO merchants(household_id, name, normalized, logo_letter, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (household_id, clean, _normalized(clean), clean[:1].upper() or "?", now, now)).lastrowid
            else:
                merchant_id = merchant_id["id"]
            changed = conn.execute(
                f"UPDATE transactions SET merchant = ?, merchant_id = ?,"
                f" raw_merchant = COALESCE(raw_merchant, merchant), updated_at = ?"
                f" WHERE household_id = ? AND id IN ({marks})",
                tuple([clean, merchant_id, now, household_id] + ids)).rowcount
        elif action in {"reviewed", "unreviewed", "hide", "unhide"}:
            field, val = {
                "reviewed": ("reviewed_at", now),
                "unreviewed": ("reviewed_at", None),
                "hide": ("hidden", 1),
                "unhide": ("hidden", 0),
            }[action]
            if action in {"hide", "unhide"}:
                extra = ", excluded = ?"
            elif action in {"reviewed", "unreviewed"}:
                extra = ", needs_review = ?"
            else:
                extra = ""
            args = [val] + ([val] if extra else []) + [now, household_id] + ids
            changed = conn.execute(
                f"UPDATE transactions SET {field} = ?{extra}, updated_at = ?"
                f" WHERE household_id = ? AND id IN ({marks})", tuple(args)).rowcount
        elif action in {"transfer", "untransfer", "exclude", "include", "pending", "posted"}:
            field, val = {
                "transfer": ("is_transfer", 1),
                "untransfer": ("is_transfer", 0),
                "exclude": ("excluded", 1),
                "include": ("excluded", 0),
                "pending": ("is_pending", 1),
                "posted": ("is_pending", 0),
            }[action]
            changed = conn.execute(
                f"UPDATE transactions SET {field} = ?, updated_at = ? WHERE household_id = ? AND id IN ({marks})",
                tuple([val, now, household_id] + ids),
            ).rowcount
        elif action == "delete":
            changed = conn.execute(
                f"UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE household_id = ? AND id IN ({marks}) AND deleted_at IS NULL",
                tuple([now, now, household_id] + ids),
            ).rowcount
        elif action == "restore":
            changed = conn.execute(
                f"UPDATE transactions SET deleted_at = NULL, updated_at = ? WHERE household_id = ? AND id IN ({marks})",
                tuple([now, household_id] + ids),
            ).rowcount
    if changed and action in {"category", "transfer"}:
        # A fresh transfer may now have a leg in the ledger; link it while it is hot.
        for txn_id in ids[:200]:
            pair_transfers(household_id, txn_id)
    return changed


def summary(household_id: int, filters: dict[str, Any] | None = None) -> dict:
    """The boxes above the ledger, on the canonical money rules.

    Out is the month's spend net of refunds and In is income-kind money only —
    the same two numbers Reports and the Budget header print. Excluded and
    pending rows stay in the list (badged) but out of the totals; transfers stay
    out unless the Transfers filter is the one being viewed.
    """
    f = filters or {}
    where, params = _where(household_id, f)
    counted = db.query_one(f"SELECT COUNT(*) AS n FROM transactions t WHERE {where}", tuple(params))
    if f.get("kind") == "transfer":
        row = db.query_one(
            f"""SELECT COALESCE(SUM(CASE WHEN t.amount_cents < 0 THEN t.amount_cents ELSE 0 END), 0) AS out_cents,
                       COALESCE(SUM(CASE WHEN t.amount_cents > 0 THEN t.amount_cents ELSE 0 END), 0) AS in_cents
                FROM transactions t WHERE {where}""",
            tuple(params),
        )
        return {"count": counted["n"], "out": row["out_cents"], "in": row["in_cents"],
                "net": row["in_cents"] + row["out_cents"]}
    money_where = where + " AND t.excluded = 0 AND COALESCE(t.hidden, 0) = 0 AND t.is_transfer = 0"
    if f.get("pending") != "1":
        money_where += " AND t.is_pending = 0"
    money = spend.totals_from_rows(spend.rows(household_id, where=money_where, params=params))
    return {"count": counted["n"], "out": -money["expense_cents"], "in": money["income_cents"],
            "net": money["income_cents"] - money["expense_cents"]}


SPEND_GROUPS = ("weeks", "months", "years")


def _spend_bucket(day: date, group: str) -> date:
    if group == "weeks":
        return day - timedelta(days=day.weekday())
    if group == "months":
        return day.replace(day=1)
    return day.replace(month=1, day=1)


def _next_bucket(start: date, group: str) -> date:
    if group == "weeks":
        return start + timedelta(days=7)
    if group == "months":
        return date(start.year + (start.month == 12), 1 if start.month == 12 else start.month + 1, 1)
    return date(start.year + 1, 1, 1)


def _income_scope(f: dict[str, Any]) -> dict[str, Any]:
    """The filters that apply to money coming in.

    Income is a fact about the time frame, not about the selection: a category, an account,
    a search or a kind filter narrows what was spent, never what the household earned — with
    a card's refunds as the denominator the share would read 62,788% instead of 29%. Only
    the date range defines which income belongs to the frame.
    """
    return {k: v for k, v in f.items() if k in ("from", "to")}


def spend_series(household_id: int, filters: dict | None = None,
                 group: str = "auto", max_buckets: int = 260,
                 split_income: bool = False) -> dict | None:
    """Spending per week/month/year for whatever the ledger filters currently select.

    With `split_income` the same buckets also carry money in, so the card can draw a
    cash-flow chart: income above the line, outflow below it. The income side is the
    period's income (unfiltered by category/search), which lets each bar state the
    filtered spend as a share of what came in.
    """
    f = filters or {}
    where, params = _where(household_id, f)
    money_where = where + " AND t.excluded = 0 AND COALESCE(t.hidden, 0) = 0 AND t.is_transfer = 0"
    if f.get("pending") != "1":
        money_where += " AND t.is_pending = 0"
    flow = spend.rows(household_id, where=money_where, params=params)
    rows = [r for r in flow if r["kind"] != "income"]

    earned_rows: list[Any] = []
    if split_income:
        iwhere, iparams = _where(household_id, _income_scope(f))
        iwhere += " AND t.excluded = 0 AND COALESCE(t.hidden, 0) = 0 AND t.is_transfer = 0 AND t.is_pending = 0"
        earned_rows = [r for r in spend.rows(household_id, where=iwhere, params=iparams)
                       if r["kind"] == "income"]
    if not rows and not earned_rows:
        return None

    days = [date.fromisoformat(row["effective_on"]) for row in rows]
    earned_days = [date.fromisoformat(row["effective_on"]) for row in earned_rows]
    # The axis covers every period the view has data for — the filtered spend and the
    # income it is being measured against, so months without a match still show income.
    all_days = days + earned_days
    span = (max(all_days) - min(all_days)).days
    if group not in SPEND_GROUPS:
        group = "years" if span > 730 else ("months" if span > 62 else "weeks")

    totals: dict[date, int] = {}
    inflow: dict[date, int] = {}
    for day, row in zip(days, rows):
        key = _spend_bucket(day, group)
        # Net of refunds, exactly like the month total above the chart.
        totals[key] = totals.get(key, 0) - int(row["amount_cents"])
    for day, row in zip(earned_days, earned_rows):
        key = _spend_bucket(day, group)
        inflow[key] = inflow.get(key, 0) + int(row["amount_cents"])

    marks = set(totals) | set(inflow)
    start, end = min(marks), max(marks)
    buckets = []
    cursor = start
    while cursor <= end and len(buckets) < max_buckets:
        buckets.append({"day": cursor, "cents": totals.get(cursor, 0),
                        "in_cents": inflow.get(cursor, 0)})
        cursor = _next_bucket(cursor, group)

    peak = max([b["cents"] for b in buckets] + [b["in_cents"] for b in buckets])
    step = max(1, -(-len(buckets) // 6))   # about six labels, however many bars
    for i, bucket in enumerate(buckets):
        day = bucket["day"]
        if group == "weeks":
            bucket["label"] = f"{day.strftime('%b')} {day.day}"
        elif group == "months":
            bucket["label"] = day.strftime("%b '%y")
        else:
            bucket["label"] = str(day.year)
        bucket["pct"] = round(bucket["cents"] / peak * 100, 1) if peak else 0
        bucket["in_pct"] = round(bucket["in_cents"] / peak * 100, 1) if peak else 0
        # What the filtered selection took out of that period's income.
        bucket["pct_income"] = (round(bucket["cents"] / bucket["in_cents"] * 100, 1)
                                if bucket["in_cents"] else None)
        bucket["show_label"] = i % step == 0 or i == len(buckets) - 1

    spent = sum(b["cents"] for b in buckets)
    earned = sum(b["in_cents"] for b in buckets)
    return {
        "group": group,
        "buckets": buckets,
        "split": bool(split_income and earned > 0),
        "total_cents": spent,
        "income_cents": earned,
        "net_cents": earned - spent,
        "pct_income": round(spent / earned * 100, 1) if earned else None,
        "peak_cents": peak,
        "span_days": span,
        "count": sum(1 for r in rows if r["amount_cents"] < 0),
    }


def today_iso() -> str:
    return db.local_today().isoformat()