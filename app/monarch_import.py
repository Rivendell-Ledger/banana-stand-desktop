"""Import from Monarch.

Mariana's Monarch export is the household's history: 6,792 transactions back to
2022-10, using its own account names, its own 59 categories and its own flags
(Reviewed, Tags, Owner, Pending). This module turns that file into Stand rows:

* **Parse** — required columns checked, amounts into integer cents, dates into ISO,
  encodings tried in order, a row hash per line for idempotency.
* **Map** — accounts suggested by mask / name / type similarity, with a
  "history-only account" for the ones the Stand no longer has; categories
  suggested by exact name, a known synonym, or the group seed, with Monarch's
  transfer categories going to transfer handling so they never read as spending.
* **Dry run** — every count and per-year aggregate before anything is written.
* **Dedupe** — a Monarch row is a duplicate of a Stand row when the mapped
  account, the amount in cents and the effective date within ±3 days agree, one
  to one, greediest by closest date. A matched row enriches the Stand row only
  where the Stand's field is empty: the Stand always wins.
* **Apply** — one transaction, one `import_batches` row, `monarch_import_rows`
  recording what happened to every line so the batch can be undone exactly.
* **Undo** — removes the rows the batch created, replays the recorded before
  values of the rows it enriched, and deletes any account/category/tag the
  import made that is now unused.

Nothing here touches a Plaid Item, a balance of a live account, or a
net-worth snapshot.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from . import categories, csv_import, db, money, rules, spend, txledger

MAX_BYTES = csv_import.MAX_BYTES
MAX_ROWS = 60000

REQUIRED = ("date", "merchant", "category", "account", "amount")
KNOWN_COLUMNS = ("date", "merchant", "category", "account", "original statement", "notes",
                 "amount", "tags", "owner", "reviewed", "reviewed at", "reviewed by",
                 "pending", "id")

# The Monarch groups, in the order the P0 taxonomy uses. The seed list in the review
# folder carries the same shape; it lives here as code so the app ships without it.
MONARCH_GROUPS = ("Income", "Gifts & Donations", "Auto & Transport", "Housing",
                  "Bills & Utilities", "Food & Dining", "Travel & Lifestyle", "Shopping",
                  "Children", "Education", "Health & Wellness", "Financial", "Other",
                  "Business", "Transfers")

# Monarch category -> the group it belongs in (its own taxonomy, not ours).
GROUP_BY_MONARCH = {
    "paychecks": "Income", "interest": "Income", "business income": "Income",
    "other income": "Income", "gift": "Income", "ss benefits": "Income",
    "tax refund": "Income",
    "charity": "Gifts & Donations", "gifts": "Gifts & Donations", "christmas": "Gifts & Donations",
    "auto payment": "Auto & Transport", "public transit": "Auto & Transport", "gas": "Auto & Transport",
    "auto maintenance": "Auto & Transport", "parking & tolls": "Auto & Transport",
    "taxi & ride shares": "Auto & Transport",
    "mortgage": "Housing", "home improvement": "Housing", "rent": "Housing",
    "natural gas": "Bills & Utilities", "electric, water, trash": "Bills & Utilities",
    "internet & cable": "Bills & Utilities", "phone": "Bills & Utilities",
    "garbage": "Bills & Utilities",
    "restaurants & bars": "Food & Dining", "date night": "Food & Dining",
    "coffee shops": "Food & Dining", "groceries": "Food & Dining",
    "travel & vacation": "Travel & Lifestyle", "entertainment & recreation": "Travel & Lifestyle",
    "personal care": "Travel & Lifestyle", "pets": "Travel & Lifestyle",
    "golf": "Travel & Lifestyle", "fun money": "Travel & Lifestyle",
    "shopping": "Shopping", "clothing": "Shopping", "furniture & housewares": "Shopping",
    "electronics": "Shopping",
    "child care": "Children", "child activities": "Children", "homeschool": "Children",
    "allowance": "Children", "reading": "Children",
    "student loans": "Education", "education": "Education", "college savings": "Education",
    "medical": "Health & Wellness", "dentist": "Health & Wellness", "fitness": "Health & Wellness",
    "loan repayment": "Financial", "financial & legal services": "Financial",
    "financial fees": "Financial", "cash & atm": "Financial", "insurance": "Financial",
    "taxes": "Financial", "investing": "Financial", "bitcoin": "Financial",
    "uncategorized": "Other", "check": "Other", "scope creep": "Other",
    "transfer": "Transfers", "credit card payment": "Transfers",
    "balance adjustments": "Transfers", "savings": "Transfers",
}

# Monarch names that mean a category the Stand already has under another word.
SYNONYMS = {
    "restaurants & bars": "Dining out",
    "coffee shops": "Coffee",
    "date night": "Dining out",
    "electric, water, trash": "Utilities",
    "garbage": "Utilities",
    "natural gas": "Utilities",
    "internet & cable": "Internet",
    "auto payment": "Auto",
    "auto maintenance": "Auto",
    "public transit": "Transport",
    "taxi & ride shares": "Transport",
    "home improvement": "Home maintenance",
    "rent": "Rent / Mortgage",
    "travel & vacation": "Travel",
    "entertainment & recreation": "Entertainment",
    "fun money": "Entertainment",
    "furniture & housewares": "Household",
    "child care": "Childcare",
    "child activities": "Activities",
    "allowance": "Kids",
    "reading": "Kids",
    "student loans": "Loan Repayment",
    "education": "School",
    "dentist": "Medical",
    "financial & legal services": "Fees & Interest",
    "financial fees": "Fees & Interest",
    "cash & atm": "Fees & Interest",
    "paychecks": "Paycheck",
    "interest": "Interest & dividends",
    "other income": "Other income",
    "gifts": "Gift",
    "ss benefits": "SS Benefits",
    "tax refund": "Tax Refund",
    "groceries": "Groceries",
    "gas": "Gas",
    "phone": "Phone",
    "insurance": "Insurance",
    "taxes": "Taxes",
    "medical": "Medical",
    "fitness": "Fitness",
    "pets": "Pets",
    "golf": "Golf",
    "clothing": "Clothing",
    "electronics": "Electronics",
    "christmas": "Christmas",
    "charity": "Charity",
    "shopping": "Shopping",
    "parking & tolls": "Parking & tolls",
    "homeschool": "Homeschool",
    "loan repayment": "Loan Repayment",
    "uncategorized": "Uncategorized",
    "scope creep": "Uncategorized",
}

# Categories that move money between the household's own pockets: Monarch files them
# as spending categories or as transfers, and either way the Stand must not count
# them as spending (a 529 contribution is not a grocery bill).
TRANSFER_LIKE = {
    "transfer", "credit card payment", "balance adjustments", "savings",
    "college savings", "investing", "bitcoin",
}


class ImportError_(ValueError):
    """A file or a mapping the wizard can explain to the household."""


# ---------------------------------------------------------------- parsing
def _norm(text: str | None) -> str:
    text = (text or "").strip().lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(text.split())


# The three tables above are written the way Monarch spells a category; every lookup is
# done on the normalised form, so normalise the keys once here instead of at each use.
GROUP_BY_MONARCH = {_norm(key): group for key, group in GROUP_BY_MONARCH.items()}
SYNONYMS = {_norm(key): name for key, name in SYNONYMS.items()}
TRANSFER_LIKE = {_norm(name) for name in TRANSFER_LIKE}

_MASK = re.compile(r"\(\s*\.*(\d{2,6})\s*\)\s*$")


def split_label(label: str) -> tuple[str, str]:
    """`MVB CREDIT CARD (...1343)` -> ('MVB CREDIT CARD', '1343')."""
    text = (label or "").strip()
    match = _MASK.search(text)
    if match:
        return text[: match.start()].strip(), match.group(1)
    return text, ""


def _parse_amount(text: str) -> int | None:
    cents = money.parse_money(text)
    return cents


def row_hash(account_label: str, day: str, cents: int, merchant: str, monarch_id: str) -> str:
    """One line of Monarch's file, stable across re-runs and mapping changes."""
    key = f"monarch|{monarch_id or ''}|{account_label}|{day}|{cents}|{_norm(merchant)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def parse_transactions(content: bytes) -> dict:
    """Read Monarch's transactions export. Raises ImportError_ with a readable reason."""
    if not content:
        raise ImportError_("That file is empty.")
    if len(content) > MAX_BYTES:
        raise ImportError_("That file is larger than 10 MB.")
    text = csv_import.decode(content)
    delimiter = csv_import.detect_delimiter(text[:4096])
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw = [r for r in reader if any((c or "").strip() for c in r)]
    if not raw:
        raise ImportError_("No rows found in that file.")
    header = [(h or "").strip() for h in raw[0]]
    lower = [h.lower() for h in header]
    missing = [name for name in REQUIRED if name not in lower]
    if missing:
        raise ImportError_(
            "That does not look like Monarch's transactions export — it is missing "
            + ", ".join(missing)
            + ". Expected columns: Date, Merchant, Category, Account, Original Statement, "
              "Notes, Amount, Tags, Owner, Reviewed, Pending, Id."
        )
    if len(raw) - 1 > MAX_ROWS:
        raise ImportError_(f"That file has more than {MAX_ROWS:,} rows.")
    index = {name: i for i, name in enumerate(lower)}

    def cell(row: list[str], name: str) -> str:
        i = index.get(name)
        if i is None or i >= len(row):
            return ""
        return (row[i] or "").strip()

    rows: list[dict] = []
    invalid = 0
    bad_examples: list[int] = []
    for number, row in enumerate(raw[1:], start=2):
        day = csv_import.parse_date(cell(row, "date"))
        cents = _parse_amount(cell(row, "amount"))
        merchant = cell(row, "merchant")[:120]
        if not day or cents is None or not merchant:
            invalid += 1
            if len(bad_examples) < 5:
                bad_examples.append(number)
            continue
        reviewed = _norm(cell(row, "reviewed"))
        tags = [t.strip()[:40] for t in re.split(r"[,;]", cell(row, "tags")) if t.strip()]
        reviewed_at = None
        if reviewed == "reviewed":
            reviewed_at = csv_import.parse_date(cell(row, "reviewed at")) or day
        rows.append({
            "monarch_id": cell(row, "id")[:64],
            "date": day,
            "merchant": merchant,
            "category": cell(row, "category"),
            "account": cell(row, "account"),
            "statement": cell(row, "original statement")[:200],
            "notes": cell(row, "notes")[:1000] or None,
            "amount_cents": cents,
            "tags": tags,
            "owner": cell(row, "owner"),
            "reviewed": reviewed == "reviewed",
            "reviewed_at": reviewed_at,
            "needs_review": reviewed == "needs review",
            "hidden": _norm(cell(row, "hidden")) in ("true", "1", "yes"),
            "pending": _norm(cell(row, "pending")) in ("true", "1", "yes"),
        })
    if not rows:
        raise ImportError_("No usable rows: every line had an unreadable date, amount or merchant.")
    for row in rows:
        row["row_hash"] = row_hash(row["account"], row["date"], row["amount_cents"],
                                   row["merchant"], row["monarch_id"])
    return {"rows": rows, "invalid": invalid, "bad_examples": bad_examples,
            "header": header, "delimiter": delimiter, "total": len(raw) - 1}


def parse_balances(content: bytes) -> dict:
    """Read Monarch's 'Download account balances' export, or say it is not one."""
    if not content:
        return {"recognised": False, "reason": "That file is empty."}
    if len(content) > MAX_BYTES:
        return {"recognised": False, "reason": "That file is larger than 10 MB."}
    try:
        text = csv_import.decode(content)
    except csv_import.ImportError_ as exc:
        return {"recognised": False, "reason": str(exc)}
    delimiter = csv_import.detect_delimiter(text[:4096])
    raw = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter)
           if any((c or "").strip() for c in r)]
    if len(raw) < 2:
        return {"recognised": False, "reason": "That file has no data rows."}
    header = [(h or "").strip().lower() for h in raw[0]]
    needed = ("date", "balance", "account")
    if not all(name in header for name in needed):
        return {"recognised": False,
                "reason": "Expected Date, Balance and Account columns — this is not Monarch's "
                          "account-balances export, so it was skipped."}
    index = {name: i for i, name in enumerate(header)}
    rows: list[dict] = []
    invalid = 0
    for raw_row in raw[1:]:
        def cell(name):
            i = index[name]
            return (raw_row[i] or "").strip() if i < len(raw_row) else ""

        day = csv_import.parse_date(cell("date"))
        cents = money.parse_money(cell("balance"))
        account = cell("account")
        if not day or cents is None or not account:
            invalid += 1
            continue
        rows.append({"date": day, "balance_cents": cents, "account": account})
    return {"recognised": bool(rows), "rows": rows, "invalid": invalid,
            "reason": "No usable balance rows." if not rows else ""}


# ---------------------------------------------------------------- account mapping
TYPE_HINTS = (
    ("credit card", "credit_card"), ("card", "credit_card"), ("visa", "credit_card"),
    ("mastercard", "credit_card"), ("amex", "credit_card"),
    ("mortgage", "mortgage"), ("heloc", "loan"), ("loan", "loan"), ("line of credit", "loan"),
    ("savings", "savings"), ("money market", "savings"), ("mma", "savings"),
    ("checking", "checking"), ("brokerage", "brokerage"), ("invest", "brokerage"),
    ("529", "529"), ("ira", "retirement"),
)

STOP_WORDS = {"the", "one", "of", "and", "a", "an", "my"}


def infer_type(label: str) -> str:
    text = (label or "").lower()
    for needle, kind in TYPE_HINTS:
        if needle in text:
            return kind
    return "checking"


def _tokens(text: str) -> set[str]:
    return {t for t in _norm(text).split() if t not in STOP_WORDS and not t.isdigit()}


def suggest_accounts(household_id: int, account_labels: list[dict]) -> list[dict]:
    """One row per distinct Monarch account, with the Stand account that looks like it.

    Score: an equal mask is the strongest signal (Monarch and Plaid usually keep the
    last four), then the name, then the tokens, then the account type. Below 40 the
    suggestion is to create a history-only account — never to guess a live one.
    """
    accounts = [dict(a) for a in db.query_all(
        """SELECT id, name, display_name, mask, type, subtype, institution, archived_at,
                  plaid_item_id
             FROM accounts WHERE household_id = ?""", (household_id,))]
    out = []
    for entry in account_labels:
        label = entry["label"]
        name, mask = split_label(label)
        want_type = infer_type(name)
        best = None
        for acct in accounts:
            if acct.get("archived_at"):
                continue
            score = 0
            acct_mask = (acct.get("mask") or "").strip()
            if mask and acct_mask and mask[-4:] == acct_mask[-4:]:
                score += 60
            acct_name = acct.get("display_name") or acct.get("name") or ""
            if _norm(name) and _norm(name) == _norm(acct_name):
                score += 50
            elif _norm(name) and (_norm(name) in _norm(acct_name) or _norm(acct_name) in _norm(name)):
                score += 25
            overlap = _tokens(name) & _tokens(acct_name)
            if overlap:
                score += min(24, 8 * len(overlap))
            if (acct.get("type") or "") == want_type:
                score += 10
            if score > (best["score"] if best else 0):
                best = {"account_id": acct["id"], "score": score,
                        "label": acct.get("display_name") or acct.get("name")}
        suggestion = {"mode": "create", "account_id": None, "type": want_type,
                      "name": name or label, "mask": mask or None, "score": 0, "label": ""}
        if best and best["score"] >= 40:
            suggestion = {"mode": "keep", "account_id": best["account_id"],
                          "type": next((a["type"] for a in accounts if a["id"] == best["account_id"]), want_type),
                          "name": name or label, "mask": mask or None,
                          "score": best["score"], "label": best["label"]}
        out.append({
            "label": label, "name": name or label, "mask": mask,
            "count": entry["count"], "first_on": entry["first_on"], "last_on": entry["last_on"],
            "suggested": suggestion,
        })
    out.sort(key=lambda r: (-r["count"], r["label"]))
    return out


def account_map_from_form(form, suggestions: list[dict]) -> dict:
    """`acct_<i>` = `keep:<id>` | `create` | `skip` -> {label: decision}."""
    mapping: dict[str, dict] = {}
    for i, entry in enumerate(suggestions):
        value = str(form.get(f"acct_{i}") or "").strip()
        if not value:
            decided = dict(entry["suggested"])
        elif value.startswith("keep:"):
            decided = {"mode": "keep", "account_id": int(value.split(":", 1)[1]),
                       "type": entry["suggested"]["type"], "name": entry["name"],
                       "mask": entry["mask"], "label": ""}
        elif value == "create":
            decided = {"mode": "create", "account_id": None,
                       "type": str(form.get(f"acct_type_{i}") or entry["suggested"]["type"]),
                       "name": entry["name"], "mask": entry["mask"], "label": ""}
        else:
            decided = {"mode": "skip", "account_id": None}
        mapping[entry["label"]] = decided
    return mapping


# ---------------------------------------------------------------- category mapping
def suggest_categories(household_id: int, counts: list[dict]) -> list[dict]:
    categories.ensure_taxonomy(household_id)
    existing = [dict(c) for c in categories.list_categories(household_id)]
    by_norm = {_norm(c["name"]): c for c in existing}
    transfer_cat = by_norm.get("transfer") or next(
        (c for c in existing if c.get("kind") == "transfer"), None)
    out = []
    for entry in counts:
        name = entry["name"] or ""
        key = _norm(name)
        chosen = None
        if key in TRANSFER_LIKE:
            chosen = {"mode": "transfer", "category_id": transfer_cat["id"] if transfer_cat else None,
                      "label": (transfer_cat or {}).get("name", "Transfer")}
        elif key in by_norm:
            chosen = {"mode": "existing", "category_id": by_norm[key]["id"],
                      "label": by_norm[key]["name"]}
        elif key in SYNONYMS and _norm(SYNONYMS[key]) in by_norm:
            target = by_norm[_norm(SYNONYMS[key])]
            chosen = {"mode": "existing", "category_id": target["id"], "label": target["name"]}
        if chosen is None:
            group = GROUP_BY_MONARCH.get(key, "Other")
            kind = "income" if group == "Income" else "expense"
            fuzzy = _fuzzy_category(key, existing)
            if fuzzy is not None:
                chosen = {"mode": "existing", "category_id": fuzzy["id"], "label": fuzzy["name"]}
            else:
                chosen = {"mode": "new", "category_id": None, "name": name[:60],
                          "group": group, "kind": kind, "label": f"New in {group}"}
        out.append({"name": name, "count": entry["count"], "suggested": chosen})
    out.sort(key=lambda r: (-r["count"], r["name"].lower()))
    return out


def _fuzzy_category(key: str, existing: list[dict]) -> dict | None:
    """Group-aware fallback: the same group, and one name's words inside the other's."""
    group = GROUP_BY_MONARCH.get(key)
    if not group:
        return None
    want = _tokens(key)
    if not want:
        return None
    for cat in existing:
        if (cat.get("group_name") or "") != group:
            continue
        have = _tokens(cat["name"])
        if have and (want <= have or have <= want):
            return cat
    return None


def category_map_from_form(form, suggestions: list[dict]) -> dict:
    mapping: dict[str, dict] = {}
    for i, entry in enumerate(suggestions):
        value = str(form.get(f"cat_{i}") or "").strip()
        if not value:
            decided = dict(entry["suggested"])
        elif value.startswith("existing:"):
            decided = {"mode": "existing", "category_id": int(value.split(":", 1)[1])}
        elif value == "transfer":
            decided = {"mode": "transfer", "category_id": None}
        elif value in ("none", "skip"):
            decided = {"mode": "none"}
        elif value.startswith("new:"):
            decided = {"mode": "new", "group": value.split(":", 1)[1], "name": entry["name"][:60]}
        else:
            decided = dict(entry["suggested"])
        decided["name"] = decided.get("name") or entry["name"]
        decided["group"] = decided.get("group") or GROUP_BY_MONARCH.get(_norm(entry["name"]), "Other")
        decided["kind"] = decided.get("kind") or ("income" if decided["group"] == "Income" else "expense")
        mapping[entry["name"]] = decided
    return mapping


# ---------------------------------------------------------------- the plan
def _account_rows(household_id: int, account_ids: list[int], start: str, end: str) -> dict:
    if not account_ids:
        return {}
    marks = ",".join("?" for _ in account_ids)
    rows = db.query_all(
        f"""SELECT t.id, t.account_id, t.amount_cents, {spend.EFFECTIVE} AS eff,
                   t.notes, t.owner_person, t.reviewed_at, t.reviewed_by,
                   COALESCE(t.needs_review, 0) AS needs_review,
                   COALESCE(t.hidden, 0) AS hidden, t.merchant
              FROM transactions t
             WHERE t.household_id = ? AND t.deleted_at IS NULL
               AND t.account_id IN ({marks})
               AND {spend.EFFECTIVE} BETWEEN ? AND ?""",
        (household_id, *account_ids, start, end),
    )
    index: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        item = dict(row)
        item["taken"] = False
        index[(item["account_id"], item["amount_cents"])].append(item)
    for bucket in index.values():
        bucket.sort(key=lambda r: r["eff"])
    return index


def _tags_on(household_id: int, txn_ids: list[int]) -> dict[int, set[str]]:
    if not txn_ids:
        return {}
    marks = ",".join("?" for _ in txn_ids)
    rows = db.query_all(
        f"""SELECT tt.transaction_id, g.name FROM transaction_tags tt
              JOIN tags g ON g.id = tt.tag_id WHERE tt.transaction_id IN ({marks})""",
        tuple(txn_ids),
    )
    out: dict[int, set[str]] = defaultdict(set)
    for row in rows:
        out[row["transaction_id"]].add(row["name"])
    return out


def _members(household_id: int) -> list[str]:
    return [r["display_name"] for r in db.query_all(
        "SELECT display_name FROM users WHERE household_id = ? ORDER BY id", (household_id,))]


def _owner_person(owner: str, members: list[str]) -> int:
    text = _norm(owner)
    if not text or text == "shared":
        return 0
    for i, name in enumerate(members, start=1):
        if text == _norm(name):
            return i
    return 0


def build_plan(household_id: int, parsed: dict, acct_map: dict, cat_map: dict,
               filename: str = "") -> dict:
    """Everything the dry-run shows and the apply needs. Writes nothing."""
    rows = parsed["rows"]
    members = _members(household_id)
    accounts = {a["id"]: dict(a) for a in db.query_all(
        "SELECT id, name, display_name, type, plaid_item_id FROM accounts WHERE household_id = ?",
        (household_id,))}
    category_rows = {c["id"]: dict(c) for c in categories.list_categories(household_id)}
    existing_tags = {r["name"] for r in db.query_all(
        "SELECT name FROM tags WHERE household_id = ?", (household_id,))}
    known_merchants = {r["normalized"] for r in db.query_all(
        "SELECT normalized FROM merchants WHERE household_id = ?", (household_id,))}
    already = {r["row_hash"] for r in db.query_all(
        "SELECT row_hash FROM monarch_import_rows WHERE household_id = ?", (household_id,))}

    warnings: list[str] = []
    kept_accounts = {label: d for label, d in acct_map.items() if d.get("mode") != "skip"}
    live_ids = sorted({int(d["account_id"]) for d in kept_accounts.values()
                       if d.get("mode") == "keep" and d.get("account_id")})
    dates = [r["date"] for r in rows]
    start = (date.fromisoformat(min(dates)) - timedelta(days=3)).isoformat()
    end = (date.fromisoformat(max(dates)) + timedelta(days=3)).isoformat()
    stand_index = _account_rows(household_id, live_ids, start, end)

    by_account: dict[str, dict] = {}
    by_year: dict[str, dict] = defaultdict(lambda: {"count": 0, "income_cents": 0,
                                                    "expense_cents": 0, "transfers": 0})
    decisions: list[dict] = []
    new_categories: dict[str, dict] = {}
    new_tags: dict[str, int] = defaultdict(int)
    new_merchants: set[str] = set()
    matched_ids: list[int] = []
    counts = {"total": len(rows), "import": 0, "duplicate": 0, "already_imported": 0,
              "enrich": 0, "skipped_account": 0, "conflict": 0}

    for row in rows:
        decision = dict(row)
        acct = kept_accounts.get(row["account"])
        if acct is None:
            counts["skipped_account"] += 1
            continue
        if acct["mode"] == "keep":
            decision["account_id"] = int(acct["account_id"])
            decision["history_only"] = False
        else:
            decision["account_id"] = None
            decision["history_only"] = True
        cat = cat_map.get(row["category"] or "", {"mode": "none"})
        decision["category_mode"] = cat.get("mode", "none")
        decision["category_id"] = cat.get("category_id") if cat.get("mode") in ("existing", "transfer") else None
        decision["new_category"] = (cat.get("name") if cat.get("mode") == "new" else None)
        decision["category_group"] = cat.get("group")
        decision["category_kind"] = cat.get("kind", "expense")
        decision["is_transfer"] = 1 if cat.get("mode") == "transfer" else 0
        if cat.get("mode") == "new":
            bucket = new_categories.setdefault(cat["name"], {
                "name": cat["name"], "group": cat.get("group", "Other"),
                "kind": cat.get("kind", "expense"), "count": 0})
            bucket["count"] += 1
        for tag in row["tags"]:
            if tag.lower() not in {t.lower() for t in existing_tags}:
                new_tags[tag] += 1
        if txledger.normalize(row["merchant"]) not in known_merchants:
            new_merchants.add(txledger.normalize(row["merchant"]))

        account_entry = by_account.setdefault(row["account"], {
            "label": row["account"], "count": 0, "matched": 0, "first_on": row["date"],
            "last_on": row["date"], "history_only": decision["history_only"]})
        account_entry["count"] += 1
        account_entry["first_on"] = min(account_entry["first_on"], row["date"])
        account_entry["last_on"] = max(account_entry["last_on"], row["date"])
        account_entry["stand_label"] = (
            (accounts.get(decision["account_id"]) or {}).get("display_name")
            or (accounts.get(decision["account_id"]) or {}).get("name") or "")

        year = by_year[row["date"][:4]]
        year["count"] += 1
        if decision["is_transfer"]:
            year["transfers"] += 1
        elif row["amount_cents"] >= 0:
            year["income_cents"] += row["amount_cents"]
        else:
            year["expense_cents"] += -row["amount_cents"]

        if row["row_hash"] in already:
            decision["action"] = "already"
            counts["already_imported"] += 1
            decisions.append(decision)
            continue
        match = _match(stand_index, decision) if decision["account_id"] else None
        if match is None:
            decision["action"] = "create"
            counts["import"] += 1
        else:
            decision["action"] = "match"
            decision["match_id"] = match["id"]
            counts["duplicate"] += 1
            account_entry["matched"] += 1
            matched_ids.append(match["id"])
            decision["enrich"] = _enrichment(match, decision, members)
            if decision["enrich"]:
                counts["enrich"] += 1
        decisions.append(decision)

    tag_index = _tags_on(household_id, matched_ids)
    for decision in decisions:
        if decision.get("action") != "match" or not decision.get("enrich"):
            continue
        have = tag_index.get(decision["match_id"], set())
        tags = [t for t in decision["enrich"].get("tags", []) if t not in have]
        if tags:
            decision["enrich"]["tags"] = tags
        elif "tags" in decision["enrich"]:
            decision["enrich"].pop("tags")

    if counts["already_imported"]:
        warnings.append(f"{counts['already_imported']} rows are already in the ledger from an "
                        f"earlier Monarch import and will be skipped.")
    if parsed.get("invalid"):
        warnings.append(f"{parsed['invalid']} rows could not be read (unreadable date, amount or "
                        f"merchant) and are left out.")
    history_only = [a["label"] for a in by_account.values() if a["history_only"]]
    if history_only:
        noun = "One account has" if len(history_only) == 1 else f"{len(history_only)} accounts have"
        warnings.append(f"{noun} no counterpart in the Stand and will be created as history-only: "
                        f"no balance, out of net worth and safe-to-spend.")
    pending = sum(1 for r in rows if r["pending"])
    if pending:
        warnings.append(f"{pending} rows are marked pending by Monarch; they import as pending and "
                        f"stay in the review queue.")
    uncategorised = sum(1 for d in decisions if d.get("action") == "create" and d.get("category_mode") == "none")
    if uncategorised:
        warnings.append(f"{uncategorised} rows will import with no category.")

    return {
        "filename": filename,
        "rows_total": len(rows),
        "invalid": parsed.get("invalid", 0),
        "bad_examples": parsed.get("bad_examples", []),
        "counts": counts,
        "date_min": min(dates)[:10],
        "date_max": max(dates)[:10],
        "by_account": sorted(by_account.values(), key=lambda r: -r["count"]),
        "by_year": [{"year": y, **by_year[y]} for y in sorted(by_year)],
        "new_categories": sorted(new_categories.values(), key=lambda r: -r["count"]),
        "new_tags": [{"name": n, "count": c} for n, c in
                     sorted(new_tags.items(), key=lambda kv: -kv[1])],
        "new_merchants": len(new_merchants),
        "warnings": warnings,
        "decisions": decisions,
        "accounts": {label: dict(d, label=label) for label, d in kept_accounts.items()},
        "categories": {name: dict(d, name=name) for name, d in cat_map.items()
                       if d.get("mode") != "skip"},
    }


def _match(index: dict, decision: dict) -> dict | None:
    """Closest Stand row on the same account and amount within ±3 days, one to one."""
    bucket = index.get((decision["account_id"], decision["amount_cents"])) or []
    want = date.fromisoformat(decision["date"])
    best = None
    best_gap = None
    for row in bucket:
        if row["taken"]:
            continue
        gap = abs((date.fromisoformat(row["eff"]) - want).days)
        if gap > 3:
            continue
        if best is None or gap < best_gap:
            best, best_gap = row, gap
    if best is not None:
        best["taken"] = True
    return best


def _enrichment(stand: dict, decision: dict, members: list[str]) -> dict:
    """Only fill what the Stand leaves empty: the household's own edits always win."""
    out: dict = {}
    if not (stand.get("notes") or "").strip() and (decision.get("notes") or "").strip():
        out["notes"] = decision["notes"]
    if decision.get("owner") and not stand.get("owner_person"):
        owner = _owner_person(decision["owner"], members)
        if owner:
            out["owner_person"] = owner
    if decision.get("reviewed_at") and not stand.get("reviewed_at"):
        out["reviewed_at"] = f"{decision['reviewed_at']}T00:00:00Z"
        out["reviewed_by"] = 0
    if decision.get("hidden") and not stand.get("hidden"):
        out["hidden"] = 1
        out["excluded"] = 1
    if decision.get("tags"):
        out["tags"] = list(decision["tags"])
    return out


# ---------------------------------------------------------------- apply
def _ensure_category(conn, household_id: int, name: str, group: str, kind: str, now: str) -> int:
    row = conn.execute(
        "SELECT id FROM categories WHERE household_id = ? AND lower(name) = lower(?)",
        (household_id, name)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        """INSERT INTO categories(household_id, name, kind, group_name, sort_order, created_at)
           VALUES (?,?,?,?,?,?)""",
        (household_id, name[:60], kind, group, 0, now))
    return cur.lastrowid


def _ensure_tag(conn, household_id: int, name: str, now: str, created: dict | None = None) -> int:
    row = conn.execute("SELECT id FROM tags WHERE household_id = ? AND name = ?",
                       (household_id, name)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute("INSERT INTO tags(household_id, name, color) VALUES (?,?,?)",
                       (household_id, name[:40], None))
    if created is not None:
        created["tags"].append(cur.lastrowid)
        created.setdefault("tag_names", []).append(name[:40])
    return cur.lastrowid


def apply(household_id: int, plan: dict, *, user_id: int | None = None,
          filename: str = "") -> dict:
    """Write the plan in one transaction and record enough to undo it exactly."""
    now = db.utcnow()
    members = _members(household_id)
    created = {"accounts": [], "categories": [], "tags": []}
    result = {"imported": 0, "matched": 0, "enriched": 0, "already_imported": 0,
              "new_categories": 0, "new_tags": 0, "new_accounts": 0, "batch_id": None}
    rows = [d for d in plan["decisions"] if d.get("action") in ("create", "match")]
    with db.session_scope() as conn:
        batch = conn.execute(
            """INSERT INTO import_batches(household_id, filename, row_count, imported_count,
                   duplicate_count, created_at, kind, source)
               VALUES (?,?,?,0,0,?,'monarch',?)""",
            (household_id, (filename or "monarch.csv")[:160], plan["rows_total"], now,
             "monarch-export")).lastrowid
        result["batch_id"] = batch
        account_ids: dict[str, int] = {}
        for label, decision in plan["accounts"].items():
            if decision.get("mode") == "keep":
                account_ids[label] = int(decision["account_id"])
                continue
            cur = conn.execute(
                """INSERT INTO accounts(household_id, name, mask, type, currency,
                       current_balance_cents, include_in_net_worth, include_in_budget,
                       is_manual, archived_at, created_at, updated_at, history_only, owner_person)
                   VALUES (?,?,?,?,'USD',0,0,0,1,?,?,?,1,0)""",
                (household_id, (decision.get("name") or label)[:80],
                 (decision.get("mask") or None), decision.get("type") or "checking",
                 now, now, now))
            account_ids[label] = cur.lastrowid
            created["accounts"].append(cur.lastrowid)
        result["new_accounts"] = len(created["accounts"])

        category_ids: dict[tuple, int] = {}
        for name, decision in plan["categories"].items():
            if decision.get("mode") == "existing":
                category_ids[("name", name)] = int(decision["category_id"])
            elif decision.get("mode") == "transfer":
                cid = decision.get("category_id")
                if not cid:
                    cid = _ensure_category(conn, household_id, "Transfer", "Transfers", "transfer", now)
                category_ids[("name", name)] = int(cid)
            elif decision.get("mode") == "new":
                before = conn.execute(
                    "SELECT id FROM categories WHERE household_id = ? AND lower(name) = lower(?)",
                    (household_id, decision["name"])).fetchone()
                cid = _ensure_category(conn, household_id, decision["name"],
                                       decision.get("group", "Other"),
                                       decision.get("kind", "expense"), now)
                category_ids[("name", name)] = cid
                if not before:
                    created["categories"].append(cid)
        result["new_categories"] = len(created["categories"])

        # Merchants: one row per normalised name, so the ledger's merchant column and
        # the Settings page agree from the first paint.
        merchant_ids: dict[str, int] = {}
        for row in rows:
            if row["action"] != "create":
                continue
            norm = txledger.normalize(row["merchant"])
            if not norm or norm in merchant_ids:
                continue
            found = conn.execute(
                "SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                (household_id, norm)).fetchone()
            if found:
                merchant_ids[norm] = found["id"]
                continue
            alias = rules.alias_for(household_id, row["merchant"])
            cur = conn.execute(
                """INSERT OR IGNORE INTO merchants(household_id, name, normalized, logo_letter,
                       recurring, created_at, updated_at) VALUES (?,?,?,?,0,?,?)""",
                (household_id, (alias or row["merchant"])[:80], norm, norm[:1].upper(), now, now))
            merchant_ids[norm] = cur.lastrowid or conn.execute(
                "SELECT id FROM merchants WHERE household_id = ? AND normalized = ?",
                (household_id, norm)).fetchone()["id"]

        for row in rows:
            if row["action"] == "match":
                result["matched"] += 1
                enrich = row.get("enrich") or {}
                before_json = None
                if enrich:
                    before_json = _enrich(conn, household_id, row, enrich, now, result, created)
                conn.execute(
                    """INSERT OR IGNORE INTO monarch_import_rows(household_id, batch_id, monarch_id,
                           row_hash, transaction_id, account_id, action, before_json, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (household_id, batch, row.get("monarch_id"), row["row_hash"],
                     row.get("match_id"), row.get("account_id"),
                     "enriched" if enrich else "duplicate", before_json, now))
                continue
            norm = txledger.normalize(row["merchant"])
            cat_id = category_ids.get(("name", row["category"] or ""))
            # A Monarch category is a deliberate choice by the household, so the row is
            # `manual`: the rules engine must not re-file it.
            source = "manual" if cat_id else "import"
            cur = conn.execute(
                """INSERT INTO transactions(household_id, account_id, posted_on, authorized_on,
                       amount_cents, merchant, raw_merchant, notes, category_id, category_source,
                       is_pending, is_transfer, excluded, hidden, owner_person, reviewed_at,
                       reviewed_by, needs_review, import_batch_id, merchant_id, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (household_id, account_ids[row["account"]], row["date"], row["date"],
                 row["amount_cents"], row["merchant"], row["merchant"], row.get("notes"),
                 cat_id, source, 1 if row["pending"] else 0, row["is_transfer"],
                 row["is_transfer"], 1 if row.get("hidden") else 0,
                 _owner_person(row.get("owner") or "", members),
                 f"{row['reviewed_at']}T00:00:00Z" if row.get("reviewed_at") else None,
                 0, 1 if row.get("needs_review") else 0, batch,
                 merchant_ids.get(norm), now, now),
            )
            txn_id = cur.lastrowid
            for tag in row.get("tags") or []:
                existed = conn.execute(
                    "SELECT id FROM tags WHERE household_id = ? AND name = ?",
                    (household_id, tag[:40])).fetchone()
                tag_id = _ensure_tag(conn, household_id, tag, now)
                if not existed:
                    created["tags"].append(tag_id)
                conn.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id)"
                             " VALUES (?,?)", (txn_id, tag_id))
            conn.execute(
                """INSERT OR IGNORE INTO monarch_import_rows(household_id, batch_id, monarch_id,
                       row_hash, transaction_id, account_id, action, before_json, created_at)
                   VALUES (?,?,?,?,?,?,'created',?,?)""",
                (household_id, batch, row.get("monarch_id"), row["row_hash"], txn_id,
                 account_ids[row["account"]], json.dumps({"account": row["account"]}), now))
            result["imported"] += 1

        result["new_tags"] = len(created["tags"])
        payload = {
            "filename": filename,
            "created": created,
            "accounts": {label: d.get("mode") for label, d in plan["accounts"].items()},
            "categories": {name: d.get("mode") for name, d in plan["categories"].items()},
            "by_year": plan["by_year"],
            "date_min": plan["date_min"], "date_max": plan["date_max"],
        }
        conn.execute(
            """UPDATE import_batches SET imported_count = ?, duplicate_count = ?,
                   payload_json = ? WHERE id = ?""",
            (result["imported"], result["matched"], json.dumps(payload, default=str), batch))
    return result


def _enrich(conn, household_id: int, row: dict, enrich: dict, now: str,
            result: dict, created: dict | None = None) -> str | None:
    txn_id = row["match_id"]
    before = conn.execute(
        """SELECT notes, owner_person, reviewed_at, reviewed_by, hidden, excluded
             FROM transactions WHERE id = ?""", (txn_id,)).fetchone()
    before_json = dict(before) if before else {}
    sets, params = [], []
    for field in ("notes", "owner_person", "reviewed_at", "reviewed_by", "hidden", "excluded"):
        if field in enrich:
            sets.append(f"{field} = ?")
            params.append(enrich[field])
    tags = enrich.get("tags") or []
    if not sets and not tags:
        return None
    if sets:
        sets.append("updated_at = ?")
        params.append(now)
        params.append(txn_id)
        conn.execute(f"UPDATE transactions SET {', '.join(sets)} WHERE id = ?", tuple(params))
    for tag in tags:
        tag_id = _ensure_tag(conn, household_id, tag, now, created)
        conn.execute("INSERT OR IGNORE INTO transaction_tags(transaction_id, tag_id) VALUES (?,?)",
                     (txn_id, tag_id))
        before_json.setdefault("tags_added", []).append(tag)
    result["enriched"] += 1
    return json.dumps(before_json)


# ---------------------------------------------------------------- undo
def undo(household_id: int, batch_id: int) -> dict:
    """Remove exactly what the batch wrote; replay what it overwrote; drop unused names."""
    batch = db.query_one(
        "SELECT * FROM import_batches WHERE id = ? AND household_id = ?", (batch_id, household_id))
    if batch is None:
        raise ImportError_("That import does not exist.")
    if batch["undone_at"]:
        raise ImportError_("That import was already undone.")
    marks = db.query_all(
        "SELECT * FROM monarch_import_rows WHERE batch_id = ?", (batch_id,))
    payload = json.loads(batch["payload_json"] or "{}")
    removed = restored = 0
    with db.session_scope() as conn:
        for mark in marks:
            if mark["action"] == "created" and mark["transaction_id"]:
                conn.execute("DELETE FROM transactions WHERE id = ? AND import_batch_id = ?",
                             (mark["transaction_id"], batch_id))
                removed += 1
                continue
            before = json.loads(mark["before_json"] or "{}")
            if mark["transaction_id"] and before:
                sets, params = [], []
                for field in ("notes", "owner_person", "reviewed_at", "reviewed_by",
                              "hidden", "excluded"):
                    if field in before:
                        sets.append(f"{field} = ?")
                        params.append(before[field])
                if sets:
                    params.append(mark["transaction_id"])
                    conn.execute(f"UPDATE transactions SET {', '.join(sets)} WHERE id = ?",
                                 tuple(params))
                    restored += 1
                for tag in before.get("tags_added") or []:
                    conn.execute(
                        "DELETE FROM transaction_tags WHERE transaction_id = ? AND tag_id IN"
                        " (SELECT id FROM tags WHERE household_id = ? AND name = ?)",
                        (mark["transaction_id"], household_id, tag))
        dropped = {"accounts": 0, "categories": 0, "tags": 0}
        for account_id in (payload.get("created") or {}).get("accounts") or []:
            used = conn.execute("SELECT 1 FROM transactions WHERE account_id = ? LIMIT 1",
                                (account_id,)).fetchone()
            if not used:
                conn.execute("DELETE FROM accounts WHERE id = ? AND household_id = ?",
                             (account_id, household_id))
                dropped["accounts"] += 1
        for category_id in (payload.get("created") or {}).get("categories") or []:
            used = conn.execute("SELECT 1 FROM transactions WHERE category_id = ? LIMIT 1",
                                (category_id,)).fetchone()
            if not used:
                conn.execute("DELETE FROM categories WHERE id = ? AND household_id = ?",
                             (category_id, household_id))
                dropped["categories"] += 1
        created = payload.get("created") or {}
        for tag_id in created.get("tags") or []:
            used = conn.execute("SELECT 1 FROM transaction_tags WHERE tag_id = ? LIMIT 1",
                                (tag_id,)).fetchone()
            if not used:
                conn.execute("DELETE FROM tags WHERE id = ? AND household_id = ?",
                             (tag_id, household_id))
                dropped["tags"] += 1
        # A tag first created while enriching a matched row is named here even if its id
        # slipped past the created list: remove it only while nothing still points at it.
        for name in created.get("tag_names") or []:
            used = conn.execute(
                "SELECT 1 FROM transaction_tags tt JOIN tags g ON g.id = tt.tag_id"
                " WHERE g.household_id = ? AND g.name = ? LIMIT 1", (household_id, name)).fetchone()
            if not used:
                conn.execute("DELETE FROM tags WHERE household_id = ? AND name = ?",
                             (household_id, name))
                dropped["tags"] += 1
        conn.execute("UPDATE import_batches SET undone_at = ? WHERE id = ?", (db.utcnow(), batch_id))
    return {"removed": removed, "restored": restored, "dropped": dropped}


# ---------------------------------------------------------------- balance history
def plan_balances(household_id: int, parsed: dict, account_by_label: dict) -> dict:
    """Which balance rows would fill a gap without touching a synced snapshot."""
    rows = parsed.get("rows") or []
    out = {"rows": 0, "skipped_existing": 0, "skipped_live": 0, "accounts": 0, "plan": []}
    accounts = {a["id"]: dict(a) for a in db.query_all(
        "SELECT id, name, display_name, plaid_item_id, history_only FROM accounts"
        " WHERE household_id = ?", (household_id,))}
    by_label = account_by_label or {}
    seen_accounts = set()
    for row in rows:
        decision = by_label.get(row["account"])
        if not decision or decision.get("mode") == "skip":
            continue
        if decision.get("mode") == "keep":
            account_id = int(decision["account_id"])
        else:
            # A balance for an account that does not exist yet cannot be attached; the
            # history-only account is created by the transactions import.
            continue
        account = accounts.get(account_id) or {}
        exists = db.query_one(
            "SELECT 1 FROM account_balances WHERE account_id = ? AND as_of_date = ?",
            (account_id, row["date"]))
        if exists:
            out["skipped_existing"] += 1
            continue
        if account.get("plaid_item_id"):
            first = db.query_one(
                "SELECT MIN(as_of_date) AS d FROM account_balances WHERE account_id = ?",
                (account_id,))
            if first and first["d"] and row["date"] >= first["d"]:
                out["skipped_live"] += 1
                continue
        seen_accounts.add(account_id)
        out["plan"].append({"account_id": account_id, "date": row["date"],
                            "balance_cents": row["balance_cents"]})
    out["rows"] = len(out["plan"])
    out["accounts"] = len(seen_accounts)
    return out


def apply_balances(household_id: int, balance_plan: dict) -> int:
    now = db.utcnow()
    written = 0
    with db.session_scope() as conn:
        for row in balance_plan.get("plan") or []:
            conn.execute(
                """INSERT OR IGNORE INTO account_balances(account_id, as_of_date, balance_cents,
                       source, created_at) VALUES (?,?,?,?,?)""",
                (row["account_id"], row["date"], row["balance_cents"], "monarch-history", now))
            written += 1
    return written


# ---------------------------------------------------------------- history
def history(household_id: int, limit: int = 22) -> list[dict]:
    rows = db.query_all(
        """SELECT b.*, (SELECT count(*) FROM monarch_import_rows m WHERE m.batch_id = b.id)
                  AS seen_rows
             FROM import_batches b WHERE b.household_id = ?
            ORDER BY b.id DESC LIMIT ?""", (household_id, limit))
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.get("payload_json") or "{}")
        except ValueError:
            item["payload"] = {}
        out.append(item)
    return out


def latest_batch(household_id: int, batch_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM import_batches WHERE id = ? AND household_id = ?",
                       (batch_id, household_id))
    if row is None:
        return None
    item = dict(row)
    try:
        item["payload"] = json.loads(item.get("payload_json") or "{}")
    except ValueError:
        item["payload"] = {}
    return item
