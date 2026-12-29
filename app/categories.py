"""Category taxonomy: seeding, editing, merging, archiving."""
from __future__ import annotations

from . import db

# (name, kind, children)
DEFAULT_TREE: list[tuple[str, str, list[str]]] = [
    ("Housing", "expense", ["Rent / Mortgage", "Utilities", "Home maintenance"]),
    ("Food", "expense", ["Groceries", "Dining out", "Coffee"]),
    ("Transport", "expense", ["Gas", "Auto", "Parking & tolls"]),
    ("Shopping", "expense", ["Household", "Clothing", "Electronics"]),
    ("Kids", "expense", ["School", "Activities", "Childcare"]),
    ("Health", "expense", ["Medical", "Pharmacy", "Fitness"]),
    ("Subscriptions", "expense", []),
    ("Insurance", "expense", []),
    ("Travel", "expense", []),
    ("Fees & Interest", "expense", []),
    ("Taxes", "expense", []),
]

MINIMAL = ["Uncategorized", "Income", "Transfer"]

# The fifteen groups, in Monarch's order, so a picker can print "Food & Dining" above
# the categories and the shape is familiar to a Monarch user. Groups are a second
# dimension: no category is renamed, moved or re-filed by having one.
GROUPS: tuple[str, ...] = (
    "Income",
    "Gifts & Donations",
    "Auto & Transport",
    "Housing",
    "Bills & Utilities",
    "Food & Dining",
    "Travel & Lifestyle",
    "Shopping",
    "Children",
    "Education",
    "Health & Wellness",
    "Financial",
    "Other",
    "Business",
    "Transfers",
)

# Every category the Stand ships with, mapped into a group. Matching is by name
# (case-folded) because a category is identified by its name in the taxonomy; anything
# not listed here falls back on its kind (income → Income, transfer → Transfers,
# otherwise Other), so no category can end up group-less.
GROUP_BY_CATEGORY: dict[str, str] = {
    # income
    "income": "Income",
    "paycheck": "Income",
    "interest & dividends": "Income",
    "other income": "Income",
    "ss benefits": "Income",
    "business income": "Income",
    "tax refund": "Income",
    # transfers & the system bucket
    "transfer": "Transfers",
    "uncategorized": "Other",
    # gifts
    "charity": "Gifts & Donations",
    "gift": "Gifts & Donations",
    "gifts": "Gifts & Donations",
    "christmas": "Gifts & Donations",
    # auto
    "transport": "Auto & Transport",
    "auto": "Auto & Transport",
    "gas": "Auto & Transport",
    "parking & tolls": "Auto & Transport",
    "public transit": "Auto & Transport",
    "taxi & ride shares": "Auto & Transport",
    "auto maintenance": "Auto & Transport",
    # housing
    "housing": "Housing",
    "rent / mortgage": "Housing",
    "mortgage": "Housing",
    "rent": "Housing",
    "home maintenance": "Housing",
    "home improvement": "Housing",
    # bills
    "utilities": "Bills & Utilities",
    "internet": "Bills & Utilities",
    "phone": "Bills & Utilities",
    "subscriptions": "Bills & Utilities",
    "natural gas": "Bills & Utilities",
    "electric, water, trash": "Bills & Utilities",
    # food
    "food": "Food & Dining",
    "groceries": "Food & Dining",
    "dining out": "Food & Dining",
    "coffee": "Food & Dining",
    "restaurants & bars": "Food & Dining",
    # travel & lifestyle
    "travel": "Travel & Lifestyle",
    "golf": "Travel & Lifestyle",
    "entertainment": "Travel & Lifestyle",
    "hobbies": "Travel & Lifestyle",
    # shopping
    "shopping": "Shopping",
    "household": "Shopping",
    "clothing": "Shopping",
    "electronics": "Shopping",
    # children
    "kids": "Children",
    "activities": "Children",
    "childcare": "Children",
    "kids' activities": "Children",
    # education
    "school": "Education",
    "homeschool": "Education",
    "education": "Education",
    # health
    "health": "Health & Wellness",
    "medical": "Health & Wellness",
    "pharmacy": "Health & Wellness",
    "fitness": "Health & Wellness",
    "personal care": "Health & Wellness",
    # financial
    "insurance": "Financial",
    "fees & interest": "Financial",
    "taxes": "Financial",
    "loan repayment": "Financial",
    "financial": "Financial",
    # other
    "pets": "Other",
    "other": "Other",
}


def group_for(name: str, kind: str | None = None) -> str:
    """The group a category belongs in: by name, else by kind, never empty."""
    mapped = GROUP_BY_CATEGORY.get((name or "").strip().lower())
    if mapped:
        return mapped
    if (kind or "") == "income":
        return "Income"
    if (kind or "") == "transfer":
        return "Transfers"
    return "Other"


def ensure_groups(household_id: int) -> None:
    """Create the fifteen group rows and fill any category's missing group. Idempotent.

    A group a household has already been given, or a category's group once set, is
    never overwritten — the seed only fills blanks.
    """
    with db.session_scope() as conn:
        for order, name in enumerate(GROUPS):
            conn.execute(
                "INSERT INTO category_groups(household_id, name, sort_order)"
                " VALUES (?,?,?) ON CONFLICT(household_id, name) DO NOTHING",
                (household_id, name, order),
            )
        rows = conn.execute(
            "SELECT id, name, kind FROM categories WHERE household_id = ? AND group_name IS NULL",
            (household_id,),
        ).fetchall()
        for row in rows:
            conn.execute("UPDATE categories SET group_name = ? WHERE id = ?",
                         (group_for(row["name"], row["kind"]), row["id"]))


def by_group(household_id: int, include_archived: bool = False) -> list[dict]:
    """Categories listed by group, in the group order, for a picker or a settings page.

    Archived categories keep their group and are listed with ``archived`` set (or
    omitted unless asked for), because the ledger's history still points at them.
    """
    ensure_groups(household_id)
    order = {name: index for index, name in enumerate(GROUPS)}
    groups: dict[str, list[dict]] = {}
    for cat in list_categories(household_id, include_archived=include_archived):
        groups.setdefault(cat.get("group_name") or "Other", []).append(cat)
    return [
        {"name": name, "sort_order": order.get(name, len(order)),
         "categories": sorted(groups[name], key=lambda c: (c.get("sort_order") or 0,
                                                           (c.get("name") or "").lower()))}
        for name in sorted(groups, key=lambda name: (order.get(name, len(order)), name))
    ]



def ensure_taxonomy(household_id: int) -> dict[str, int]:
    """Create any missing default categories. Safe to call on every page load."""
    existing = {
        (r["name"].lower(), r["parent_id"]): r["id"]
        for r in db.query_all("SELECT id, name, parent_id FROM categories WHERE household_id = ?", (household_id,))
    }
    now = db.utcnow()
    order = 0
    with db.session_scope() as conn:
        # Make sure the three system buckets exist (Phase 2 databases already have them).
        for name in MINIMAL:
            if (name.lower(), None) not in existing:
                kind = "income" if name == "Income" else ("transfer" if name == "Transfer" else "expense")
                cur = conn.execute(
                    "INSERT INTO categories(household_id, name, kind, is_system, sort_order, created_at)"
                    " VALUES (?,?,?,1,?,?)",
                    (household_id, name, kind, order, now),
                )
                existing[(name.lower(), None)] = cur.lastrowid
            order += 1

        for name, kind, children in DEFAULT_TREE:
            key = (name.lower(), None)
            if key not in existing:
                cur = conn.execute(
                    "INSERT INTO categories(household_id, name, kind, sort_order, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (household_id, name, kind, order, now),
                )
                existing[key] = cur.lastrowid
            parent_id = existing[key]
            order += 1
            for child in children:
                ckey = (child.lower(), parent_id)
                if ckey not in existing:
                    cur = conn.execute(
                        "INSERT INTO categories(household_id, name, kind, parent_id, sort_order, created_at)"
                        " VALUES (?,?,?,?,?,?)",
                        (household_id, child, kind, parent_id, order, now),
                    )
                    existing[ckey] = cur.lastrowid
                order += 1

        # Income children live under the system Income category.
        income_id = existing[("income", None)]
        for child in ("Paycheck", "Interest & dividends", "Other income"):
            ckey = (child.lower(), income_id)
            if ckey not in existing:
                conn.execute(
                    "INSERT INTO categories(household_id, name, kind, parent_id, sort_order, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (household_id, child, "income", income_id, order, now),
                )
                order += 1
    ensure_groups(household_id)
    return {
        r["name"].lower(): r["id"]
        for r in db.query_all("SELECT id, name FROM categories WHERE household_id = ?", (household_id,))
    }


def list_categories(household_id: int, include_archived: bool = False) -> list[dict]:
    sql = """SELECT c.*,
                    (SELECT COUNT(*) FROM transactions t
                       WHERE t.category_id = c.id AND t.deleted_at IS NULL) AS txn_count,
                    (SELECT COUNT(*) FROM transaction_splits s
                       JOIN transactions t2 ON t2.id = s.transaction_id
                       WHERE s.category_id = c.id AND t2.deleted_at IS NULL) AS split_count
             FROM categories c WHERE c.household_id = ?"""
    if not include_archived:
        sql += " AND c.archived_at IS NULL"
    sql += " ORDER BY c.sort_order, c.name COLLATE NOCASE"
    rows = db.query_all(sql, (household_id,))
    out = []
    for r in rows:
        d = dict(r)
        d["uses"] = d["txn_count"] + d["split_count"]
        out.append(d)
    return out


def tree(household_id: int) -> list[dict]:
    cats = list_categories(household_id)
    by_id = {c["id"]: c for c in cats}
    roots: list[dict] = []
    for c in cats:
        c["children"] = []
    for c in cats:
        parent = by_id.get(c["parent_id"])
        if parent is not None:
            parent["children"].append(c)
        else:
            roots.append(c)
    return roots


def get_category(household_id: int, category_id: int) -> dict | None:
    row = db.query_one(
        "SELECT * FROM categories WHERE id = ? AND household_id = ?", (category_id, household_id)
    )
    return dict(row) if row else None


def create(household_id: int, name: str, kind: str = "expense", parent_id: int | None = None,
           color: str | None = None) -> int:
    name = name.strip()[:60]
    if not name:
        raise ValueError("A category needs a name.")
    now = db.utcnow()
    max_order = db.query_one(
        "SELECT COALESCE(MAX(sort_order), 0) AS n FROM categories WHERE household_id = ?", (household_id,)
    )["n"]
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO categories(household_id, name, kind, parent_id, color, sort_order, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (household_id, name, kind, parent_id, color, max_order + 1, now),
        )
        return cur.lastrowid


def _descendants(household_id: int, category_id: int) -> set[int]:
    """Every category below `category_id`, so a parent edit cannot create a cycle."""
    found: set[int] = set()
    frontier = [category_id]
    while frontier:
        marks = ",".join("?" for _ in frontier)
        rows = db.query_all(
            f"SELECT id FROM categories WHERE household_id = ? AND parent_id IN ({marks})",
            tuple([household_id] + frontier),
        )
        frontier = [r["id"] for r in rows if r["id"] not in found]
        found.update(frontier)
    return found


def _reconcile_transfer_flag(household_id: int, category_id: int, kind: str) -> int:
    """Make `is_transfer` agree with the category's kind for every row filed here."""
    row = db.query_one("SELECT COUNT(*) AS n FROM transactions WHERE category_id = ?", (category_id,))
    db.execute(
        "UPDATE transactions SET is_transfer = ?, updated_at = ? WHERE household_id = ? AND category_id = ?",
        (1 if kind == "transfer" else 0, db.utcnow(), household_id, category_id),
    )
    return int(row["n"]) if row else 0


def update(household_id: int, category_id: int, name: str | None = None, kind: str | None = None,
           parent_id: int | None = None, color: str | None = None) -> None:
    row = get_category(household_id, category_id)
    if row is None:
        raise ValueError("No such category.")
    if row["is_system"] and (name or kind):
        raise ValueError("System categories cannot be renamed or retyped.")
    if parent_id is not None:
        parent = get_category(household_id, parent_id)
        if parent is None:
            raise ValueError("No such parent category.")
        if int(parent_id) == category_id or int(parent_id) in _descendants(household_id, category_id):
            raise ValueError("A category cannot sit inside itself.")
    db.execute(
        "UPDATE categories SET name = ?, kind = ?, parent_id = ?, color = ? WHERE id = ? AND household_id = ?",
        (name or row["name"], kind or row["kind"], parent_id, color, category_id, household_id),
    )
    new_kind = kind or row["kind"]
    if new_kind != row["kind"]:
        # Retyping a category changes what its rows mean to every report; the flag has
        # to follow, or a retyped transfer silently hides (or surfaces) spend.
        _reconcile_transfer_flag(household_id, category_id, new_kind)


def merge(household_id: int, source_id: int, target_id: int) -> int:
    """Move everything from source into target, then archive source."""
    if source_id == target_id:
        raise ValueError("Pick two different categories.")
    source = get_category(household_id, source_id)
    target = get_category(household_id, target_id)
    if source is None or target is None:
        raise ValueError("No such category.")
    if source["is_system"]:
        raise ValueError("System categories cannot be merged away.")
    now = db.utcnow()
    with db.session_scope() as conn:
        moved = conn.execute(
            "UPDATE transactions SET category_id = ?, category_source = 'manual' WHERE category_id = ? AND household_id = ?",
            (target_id, source_id, household_id),
        ).rowcount
        conn.execute("UPDATE transaction_splits SET category_id = ? WHERE category_id = ?", (target_id, source_id))
        conn.execute(
            "UPDATE category_rules SET action_value = ? WHERE household_id = ? AND action_type = 'category' AND action_value = ?",
            (str(target_id), household_id, str(source_id)),
        )
        conn.execute("UPDATE categories SET parent_id = ? WHERE parent_id = ?", (target_id, source_id))
        conn.execute("UPDATE categories SET archived_at = ?, parent_id = NULL WHERE id = ?", (now, source_id))
        # Everything now files under the target, so its kind decides the transfer flag.
        conn.execute(
            "UPDATE transactions SET is_transfer = ? WHERE household_id = ? AND category_id = ?",
            (1 if target["kind"] == "transfer" else 0, household_id, target_id),
        )
    return moved


def archive(household_id: int, category_id: int) -> None:
    row = get_category(household_id, category_id)
    if row is None:
        raise ValueError("No such category.")
    if row["is_system"]:
        raise ValueError("System categories cannot be archived.")
    db.execute("UPDATE categories SET archived_at = ? WHERE id = ? AND household_id = ?",
               (db.utcnow(), category_id, household_id))


def restore(household_id: int, category_id: int) -> None:
    db.execute("UPDATE categories SET archived_at = NULL WHERE id = ? AND household_id = ?",
               (category_id, household_id))


def name_map(household_id: int) -> dict[str, int]:
    ensure_groups(household_id)
    return {
        r["name"].lower(): r["id"]
        for r in db.query_all("SELECT id, name FROM categories WHERE household_id = ?", (household_id,))
    }


# ---------------------------------------------------------------- budget visibility
def set_budget_hidden(household_id: int, category_id: int, hidden: bool) -> None:
    """Keep a category out of the Budget tab. It stays in the taxonomy, so the ledger's
    filters and the reports still see it."""
    db.execute(
        "UPDATE categories SET hide_from_budget = ? WHERE id = ? AND household_id = ?",
        (1 if hidden else 0, category_id, household_id),
    )


def hidden_from_budget(household_id: int) -> list[dict]:
    return [dict(r) for r in db.query_all(
        """SELECT id, name FROM categories
           WHERE household_id = ? AND hide_from_budget = 1 AND archived_at IS NULL
           ORDER BY name COLLATE NOCASE""",
        (household_id,),
    )]
