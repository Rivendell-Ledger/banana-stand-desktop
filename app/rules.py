"""Category rules and merchant aliases.

The invariant: a category set by a human is never overwritten. 'manual' wins over rules,
imports and syncs.
"""
from __future__ import annotations

import json
import re
from typing import Any

from . import db, money

FIELD_LABELS = {
    "merchant": "Merchant",
    "original_statement": "Original statement",
    "amount": "Amount",
    "direction": "Direction",
    "account_id": "Account",
    "category_id": "Category",
    "pending": "Status",
}

OPS = {
    "contains": "contains",
    "not_contains": "does not contain",
    "starts_with": "starts with",
    "ends_with": "ends with",
    "equals": "is exactly",
    "regex": "matches regex",
    "gt": "is more than",
    "lt": "is less than",
    "between": "is between",
}

# Fields each op is offered for, so the builder cannot post a nonsensical pair.
FIELD_OPS = {
    "merchant": ("contains", "equals", "starts_with", "ends_with", "not_contains", "regex"),
    "original_statement": ("contains", "equals", "not_contains"),
    "amount": ("gt", "lt", "between", "equals"),
    "direction": ("equals",),
    "account_id": ("equals",),
    "category_id": ("equals",),
    "pending": ("equals",),
}

ACTION_LABELS = {
    "category": "Set category",
    "merchant": "Rename merchant",
    "tag": "Add tag",
    "exclude": "Hide from reports",
    "reviewed": "Mark reviewed",
    "owner": "Set owner",
}

FIRST_MATCH_WINS = True


# ---------------------------------------------------------------- matching
def parse_conditions(raw: list[dict]) -> list[dict]:
    clean: list[dict] = []
    for c in raw:
        field = (c.get("field") or "").strip()
        op = (c.get("op") or "").strip()
        value = str(c.get("value") or "").strip()
        if not field or not op or not value:
            continue
        if field not in FIELD_LABELS or op not in OPS:
            continue
        clean.append({"field": field, "op": op, "value": value[:120]})
    if not clean:
        raise ValueError("A rule needs at least one condition.")
    return clean


def _amount_cents(value: str) -> int | None:
    cents = money.parse_money(value)
    if cents is None:
        return None
    return abs(cents)


def matches(conditions: list[dict], txn: dict) -> bool:
    for c in conditions:
        if not _one(c, txn):
            return False
    return True


def _one(c: dict, txn: dict) -> bool:
    field, op, value = c["field"], c["op"], c["value"]

    if field in ("merchant", "original_statement"):
        if field == "original_statement":
            hay = (txn.get("raw_merchant") or "").lower()
        else:
            hay = (txn.get("raw_merchant") or txn.get("merchant") or "").lower()
        needle = value.lower()
        if op == "contains":
            return needle in hay
        if op == "not_contains":
            return needle not in hay
        if op == "starts_with":
            return hay.startswith(needle)
        if op == "ends_with":
            return hay.endswith(needle)
        if op == "equals":
            return hay == needle
        if op == "regex":
            try:
                return re.search(value, hay, re.IGNORECASE) is not None
            except re.error:
                return False
        return False

    if field == "amount":
        amount = abs(int(txn["amount_cents"]))
        if op == "between":
            parts = [p for p in re.split(r"\s*(?:\.\.|-|to)\s*", value) if p.strip()]
            if len(parts) != 2:
                return False
            low, high = _amount_cents(parts[0]), _amount_cents(parts[1])
            if low is None or high is None:
                return False
            return min(low, high) <= amount <= max(low, high)
        target = _amount_cents(value)
        if target is None:
            return False
        if op == "gt":
            return amount > target
        if op == "lt":
            return amount < target
        if op == "equals":
            return amount == target
        return False

    if field == "category_id":
        if value in ("", "none"):
            return txn.get("category_id") in (None, "")
        return str(txn.get("category_id") or "") == value

    if field == "direction":
        want = value.lower()
        if want in ("in", "income", "inflow"):
            return int(txn["amount_cents"]) > 0
        if want in ("out", "expense", "outflow"):
            return int(txn["amount_cents"]) < 0
        return False

    if field == "account_id":
        return str(txn["account_id"]) == value

    if field == "pending":
        want = value.lower() in ("1", "yes", "true", "pending")
        return bool(txn["is_pending"]) == want

    return False


# ---------------------------------------------------------------- CRUD
def list_rules(household_id: int, enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM category_rules WHERE household_id = ?"
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY priority, id"
    out = []
    for row in db.query_all(sql, (household_id,)):
        d = dict(row)
        try:
            d["conditions"] = json.loads(d["conditions_json"])
        except ValueError:
            d["conditions"] = []
        d["actions"] = actions_for(d)
        out.append(d)
    return out


def actions_for(rule: dict) -> list[dict]:
    """The rule's action list, newest shape first, legacy single action as fallback.

    Existing rules only ever had one action in `action_type`/`action_value`; the builder
    writes `actions_json`. Reading both means a rule created last year behaves exactly
    as it did and a new rule can do several things at once.
    """
    raw = rule.get("actions")
    if raw is None and rule.get("actions_json"):
        try:
            raw = json.loads(rule["actions_json"])
        except (TypeError, ValueError):
            raw = None
    clean = [a for a in (raw or []) if isinstance(a, dict) and a.get("type")]
    if clean:
        return clean
    if rule.get("action_type"):
        return [{"type": rule["action_type"], "value": rule.get("action_value")}]
    return []


def get_rule(household_id: int, rule_id: int) -> dict | None:
    row = db.query_one(
        "SELECT * FROM category_rules WHERE id = ? AND household_id = ?", (rule_id, household_id)
    )
    if row is None:
        return None
    d = dict(row)
    d["conditions"] = json.loads(d["conditions_json"])
    d["actions"] = actions_for(d)
    return d


def create_rule(household_id: int, name: str, conditions: list[dict], action_type: str,
                action_value: str | None, apply_to: str = "uncategorized",
                actions: list[dict] | None = None) -> int:
    now = db.utcnow()
    max_priority = db.query_one(
        "SELECT COALESCE(MAX(priority), 0) AS p FROM category_rules WHERE household_id = ?", (household_id,)
    )["p"]
    actions = actions or []
    primary = actions[0] if actions else {"type": action_type, "value": action_value}
    with db.session_scope() as conn:
        cur = conn.execute(
            """INSERT INTO category_rules(household_id, name, enabled, priority, conditions_json,
                   action_type, action_value, actions_json, apply_to, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (household_id, name.strip()[:80], 1, max_priority + 10, json.dumps(conditions),
             primary.get("type") or action_type, primary.get("value") or action_value,
             json.dumps(actions) if actions else None, apply_to, now, now),
        )
        return cur.lastrowid


def update_rule(household_id: int, rule_id: int, **fields) -> None:
    rule = get_rule(household_id, rule_id)
    if rule is None:
        raise ValueError("No such rule.")
    allowed = {"name", "enabled", "conditions_json", "action_type", "action_value",
               "actions_json", "apply_to", "priority"}
    sets, params = [], []
    for key, value in fields.items():
        if key in allowed:
            sets.append(f"{key} = ?")
            params.append(value)
    if not sets:
        return
    params.extend([db.utcnow(), rule_id, household_id])
    db.execute(f"UPDATE category_rules SET {', '.join(sets)}, updated_at = ? WHERE id = ? AND household_id = ?",
               tuple(params))


def delete_rule(household_id: int, rule_id: int) -> None:
    db.execute("DELETE FROM category_rules WHERE id = ? AND household_id = ?", (rule_id, household_id))


def parse_actions(raw: list[dict]) -> list[dict]:
    """Validate a posted action list. Unknown types are dropped, not stored."""
    clean: list[dict] = []
    for action in raw or []:
        kind = (action.get("type") or action.get("action_type") or "").strip()
        value = str(action.get("value") or action.get("action_value") or "").strip()
        if kind not in ACTION_LABELS:
            continue
        if kind in {"category", "merchant", "tag", "owner"} and not value:
            continue
        clean.append({"type": kind, "value": value[:120] or None})
    if not clean:
        raise ValueError("A rule needs at least one action.")
    return clean


def move_rule(household_id: int, rule_id: int, direction: str) -> bool:
    """Move a rule one place up or down. Priorities are rewritten 10, 20, 30…"""
    ordered = list_rules(household_id)
    ids = [r["id"] for r in ordered]
    if rule_id not in ids:
        return False
    index = ids.index(rule_id)
    swap = index - 1 if direction == "up" else index + 1
    if swap < 0 or swap >= len(ids):
        return False
    ids[index], ids[swap] = ids[swap], ids[index]
    now = db.utcnow()
    with db.session_scope() as conn:
        for position, rid in enumerate(ids, start=1):
            conn.execute("UPDATE category_rules SET priority = ?, updated_at = ?"
                         " WHERE id = ? AND household_id = ?",
                         (position * 10, now, rid, household_id))
    return True


def reorder_rules(household_id: int, ordered_ids: list[int]) -> int:
    """Persist a drag order. Ids not in this household are ignored."""
    owned = [r["id"] for r in list_rules(household_id)]
    order = [rid for rid in ordered_ids if rid in owned]
    order += [rid for rid in owned if rid not in order]
    now = db.utcnow()
    with db.session_scope() as conn:
        for position, rid in enumerate(order, start=1):
            conn.execute("UPDATE category_rules SET priority = ?, updated_at = ?"
                         " WHERE id = ? AND household_id = ?",
                         (position * 10, now, rid, household_id))
    return len(order)


# ---------------------------------------------------------------- applying
def _candidates(household_id: int, apply_to: str) -> list[dict]:
    # A split parent has no category of its own: its lines carry the attribution, so
    # filing one would count the same charge twice.
    sql = """SELECT t.*, COALESCE(t.authorized_on, t.posted_on) AS effective_on
             FROM transactions t
             WHERE t.household_id = ? AND t.deleted_at IS NULL AND t.category_source != 'manual'
               AND NOT EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = t.id)"""
    params: list[Any] = [household_id]
    if apply_to == "uncategorized":
        sql += """ AND (t.category_id IS NULL OR t.category_id IN
                        (SELECT id FROM categories WHERE household_id = ? AND name = 'Uncategorized'))"""
        params.append(household_id)
    return [dict(r) for r in db.query_all(sql, tuple(params))]


def preview(household_id: int, conditions: list[dict], apply_to: str = "uncategorized",
            sample: int = 5) -> dict:
    hits = [t for t in _candidates(household_id, apply_to) if matches(conditions, t)]
    return {"count": len(hits), "sample": hits[:sample]}


def _apply_action(household_id: int, rule: dict, txn_id: int) -> None:
    """Apply every action the rule carries, in order.

    One action is the common case; the builder can chain several (file it, tag it, hide
    it). Each type maps onto exactly the write the old single-action engine did, so a
    legacy rule is a one-item list.
    """
    for action in actions_for(rule):
        _apply_one(household_id, action.get("type"), action.get("value"), txn_id)


def _apply_one(household_id: int, action: str, value, txn_id: int) -> None:
    now = db.utcnow()
    if action == "category" and value:
        # A rule may only file a category this household owns; an imported or stale
        # rule with another household's id would hide the row from every picker.
        try:
            category_id = int(value)
        except (TypeError, ValueError):
            return
        kind = db.query_one("SELECT kind FROM categories WHERE id = ? AND household_id = ?",
                            (category_id, household_id))
        if kind is None:
            return
        # The flag follows the category kind in both directions: a rule that files a row
        # out of Transfer must stop excluding it from spend.
        db.execute(
            "UPDATE transactions SET category_id = ?, category_source = 'rule', is_transfer = ?,"
            " updated_at = ? WHERE id = ?",
            (category_id, 1 if kind["kind"] == "transfer" else 0, now, txn_id),
        )
    elif action == "tag" and value:
        row = db.query_one("SELECT id FROM tags WHERE household_id = ? AND name = ? COLLATE NOCASE",
                           (household_id, value))
        tag_id = row["id"] if row else db.execute(
            "INSERT INTO tags(household_id, name) VALUES (?,?)", (household_id, value)
        )
        db.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
                   (txn_id, tag_id))
    elif action == "transfer":
        db.execute("UPDATE transactions SET is_transfer = 1, updated_at = ? WHERE id = ?", (now, txn_id))
    elif action == "exclude":
        db.execute("UPDATE transactions SET excluded = 1, hidden = 1, updated_at = ? WHERE id = ?",
                   (now, txn_id))
    elif action == "merchant" and value:
        # A rename: the statement line (raw_merchant) is preserved, the display name moves.
        clean = str(value).strip()[:120]
        if clean:
            merchant_id = None
            row = db.query_one("SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                               (household_id, " ".join(re.sub(r"[^a-z0-9&'\s]", " ", clean.lower()).split())[:80]))
            if row:
                merchant_id = row["id"]
            if merchant_id is None:
                merchant_id = db.execute(
                    "INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                    (household_id, clean, " ".join(re.sub(r"[^a-z0-9&'\s]", " ", clean.lower()).split())[:80],
                     clean[:1].upper() or "?", now, now)) or None
            db.execute(
                "UPDATE transactions SET merchant = ?, merchant_id = ?,"
                " raw_merchant = COALESCE(raw_merchant, merchant), updated_at = ? WHERE id = ?",
                (clean, merchant_id, now, txn_id))
    elif action == "reviewed":
        db.execute("UPDATE transactions SET reviewed_at = ?, is_pending = 0, updated_at = ? WHERE id = ?",
                   (now, now, txn_id))
    elif action == "owner":
        try:
            person = int(value or 0)
        except (TypeError, ValueError):
            person = 0
        db.execute("UPDATE transactions SET owner_person = ?, updated_at = ? WHERE id = ?",
                   (person, now, txn_id))


def _uncategorized(household_id: int, txn: dict) -> bool:
    """True when the row carries no category, or the system Uncategorized one."""
    if txn["category_id"] is None:
        return True
    row = db.query_one("SELECT name FROM categories WHERE id = ? AND household_id = ?",
                       (txn["category_id"], household_id))
    return bool(row and row["name"] == "Uncategorized")


def apply_to_transaction(household_id: int, txn_id: int) -> int | None:
    """Run the rule list over one transaction. Returns the rule id that fired.

    The rule's own `apply_to` is honoured here rather than trusted to the caller: a
    rule scoped to uncategorised rows must not refile a categorised one.
    """
    txn = db.query_one("SELECT * FROM transactions WHERE id = ? AND household_id = ?", (txn_id, household_id))
    if txn is None or txn["category_source"] == "manual":
        return None
    # A split parent has no category of its own; its lines already attribute the money.
    if db.query_one("SELECT 1 FROM transaction_splits WHERE transaction_id = ?", (txn_id,)):
        return None
    open_row = _uncategorized(household_id, dict(txn))
    for rule in list_rules(household_id, enabled_only=True):
        if rule["apply_to"] == "uncategorized" and not open_row:
            continue
        if matches(rule["conditions"], dict(txn)):
            _apply_action(household_id, rule, txn_id)
            db.execute(
                "UPDATE category_rules SET match_count = match_count + 1, last_run_at = ? WHERE id = ?",
                (db.utcnow(), rule["id"]),
            )
            if FIRST_MATCH_WINS:
                return rule["id"]
    return None


def run_history(household_id: int, rule_id: int) -> int:
    rule = get_rule(household_id, rule_id)
    if rule is None:
        raise ValueError("No such rule.")
    hits = [t for t in _candidates(household_id, rule["apply_to"]) if matches(rule["conditions"], t)]
    for txn in hits:
        _apply_action(household_id, rule, txn["id"])
    db.execute(
        "UPDATE category_rules SET match_count = match_count + ?, last_run_at = ? WHERE id = ?",
        (len(hits), db.utcnow(), rule_id),
    )
    return len(hits)


def learn_merchant_rule(household_id: int, merchant: str, category_id: int) -> tuple[int, bool, int]:
    """Make "merchant contains X → category" from a single edit, then sweep.

    Reuses an existing rule with the same single merchant condition instead of
    piling up duplicates when the same merchant is recategorised twice.
    """
    needle = merchant.strip()[:80]
    if not needle:
        raise ValueError("Merchant is required.")
    existing = None
    for rule in list_rules(household_id):
        conds = rule["conditions"]
        if rule["action_type"] != "category" or len(conds) != 1:
            continue
        cond = conds[0]
        if (cond.get("field") == "merchant" and cond.get("op") in ("contains", "equals")
                and str(cond.get("value", "")).strip().lower() == needle.lower()):
            existing = rule
            break
    if existing is not None:
        db.execute(
            "UPDATE category_rules SET action_value = ?, enabled = 1, updated_at = ?"
            " WHERE id = ? AND household_id = ?",
            (str(category_id), db.utcnow(), existing["id"], household_id),
        )
        rule_id, created = existing["id"], False
    else:
        cat = db.query_one("SELECT name FROM categories WHERE id = ? AND household_id = ?",
                           (category_id, household_id))
        label = f"{needle[:40]} → {cat['name'] if cat else 'Category'}"
        rule_id = create_rule(household_id, label,
                              [{"field": "merchant", "op": "contains", "value": needle}],
                              "category", str(category_id), "uncategorized")
        created = True
    return rule_id, created, run_history(household_id, rule_id)


def rule_summary(rule: dict) -> str:
    parts = []
    for c in rule["conditions"]:
        parts.append(f"{FIELD_LABELS.get(c['field'], c['field'])} {OPS.get(c['op'], c['op'])} “{c['value']}”")
    return " and ".join(parts)


# ---------------------------------------------------------------- aliases
_PREFIX_NOISE = re.compile(r"\b(sq|tst|pos|ach|ppd|web|tel|debit|credit|purchase|payment|pmt|ref)\b[\s*]*", re.I)
_STAR_SUFFIX = re.compile(r"[*#]\s*[0-9A-Za-z]{3,}\s*$")
_TRAILING_NOISE = re.compile(r"[\s#*\-]+\d{2,}.*$")


def normalize_merchant(raw: str) -> str:
    text = (raw or "").lower().strip()
    text = _PREFIX_NOISE.sub(" ", text)
    text = _STAR_SUFFIX.sub("", text)
    text = _TRAILING_NOISE.sub("", text)
    text = re.sub(r"[^a-z0-9&'\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:60]


def alias_for(household_id: int, raw: str) -> str | None:
    row = db.query_one(
        "SELECT alias FROM merchant_aliases WHERE household_id = ? AND pattern = ?",
        (household_id, normalize_merchant(raw)),
    )
    return row["alias"] if row else None


def set_alias(household_id: int, raw: str, alias: str) -> None:
    pattern = normalize_merchant(raw)
    if not pattern or not alias.strip():
        raise ValueError("Both the raw merchant and the alias are required.")
    db.execute(
        "INSERT INTO merchant_aliases(household_id, pattern, alias, created_at) VALUES (?,?,?,?)"
        " ON CONFLICT(household_id, pattern) DO UPDATE SET alias = excluded.alias",
        (household_id, pattern, alias.strip()[:60], db.utcnow()),
    )


def list_aliases(household_id: int) -> list[dict]:
    rows = db.query_all(
        "SELECT * FROM merchant_aliases WHERE household_id = ? ORDER BY alias COLLATE NOCASE", (household_id,)
    )
    return [dict(r) for r in rows]


def apply_alias_to_history(household_id: int) -> int:
    """Rewrite merchant names for rows whose raw string matches an alias."""
    changed = 0
    for row in db.query_all(
        """SELECT t.id, t.merchant, t.raw_merchant FROM transactions t
           WHERE t.household_id = ? AND t.deleted_at IS NULL""",
        (household_id,),
    ):
        raw = row["raw_merchant"] or row["merchant"]
        alias = alias_for(household_id, raw)
        if alias and alias != row["merchant"]:
            db.execute(
                "UPDATE transactions SET merchant = ?, raw_merchant = COALESCE(raw_merchant, ?), updated_at = ?"
                " WHERE id = ?",
                (alias, raw, db.utcnow(), row["id"]),
            )
            changed += 1
    return changed
