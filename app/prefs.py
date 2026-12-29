"""Per-user shell preferences, stored in the database.

The rule for the 2.0 shell is that anything the server needs to know before the first
paint lives in SQLite, keyed by user — never in localStorage. That covers the theme, the
privacy veil, the sidebar's collapsed state and the display/preferences form.

`get()` always answers a complete dict: a user who has never saved anything reads the
same defaults the schema declares, so callers never branch on "no row".
"""
from __future__ import annotations

from . import db

# key -> (default, allowed values or None for free text/int)
FIELDS: dict[str, tuple] = {
    "theme": ("dark", ("dark", "light", "system")),
    "privacy": (0, None),
    "density": ("comfortable", ("comfortable", "compact")),
    "sidebar_collapsed": (0, None),
    # The ledger has always opened on the whole history; P2 made the range a preset the
    # household can pin. Defaulting to "all" preserves that first impression.
    "default_range": ("all", ("this_month", "last_month", "last_30", "last_90", "ytd",
                              "last_year", "all")),
    "first_day_of_week": (0, None),
    "mark_new_review": (1, None),
    "mark_uncategorized_review": (1, None),
    "allow_pending_edits": (1, None),
    "show_investment_txns": (1, None),
    "page_size": (50, (25, 50, 100, 200)),
}

BOOL_FIELDS = ("privacy", "sidebar_collapsed", "mark_new_review",
               "mark_uncategorized_review", "allow_pending_edits",
               "show_investment_txns")
INT_FIELDS = ("first_day_of_week", "page_size")


def defaults() -> dict:
    return {key: spec[0] for key, spec in FIELDS.items()}


def _clean(key: str, value):
    """Coerce one value into its column's shape. Unknown keys never reach the DB."""
    if key not in FIELDS:
        return None
    default, allowed = FIELDS[key]
    if key in BOOL_FIELDS:
        if isinstance(value, str):
            return 1 if value.strip().lower() in {"1", "true", "on", "yes"} else 0
        return 1 if value else 0
    if key in INT_FIELDS:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return default
        if allowed and number not in allowed:
            return default
        return number
    text = str(value or "").strip()
    if allowed and text not in allowed:
        return default
    return text or default


def ensure(user_id: int) -> None:
    """Create the row (once) so an UPDATE later always lands."""
    if not user_id:
        return
    db.execute(
        "INSERT INTO user_prefs(user_id, updated_at) VALUES (?, ?)"
        " ON CONFLICT(user_id) DO NOTHING",
        (user_id, db.utcnow()),
    )


def get(user_id: int, key: str | None = None):
    """The whole preference set, or one value (with its default when unset)."""
    out = defaults()
    if user_id:
        try:
            row = db.query_one("SELECT * FROM user_prefs WHERE user_id = ?", (user_id,))
        except Exception:  # a database restored before migration 022 still renders
            row = None
        if row is not None:
            for field in FIELDS:
                try:
                    value = row[field]
                except (IndexError, KeyError):
                    continue
                if value is not None:
                    out[field] = value
    return out if key is None else out.get(key, defaults().get(key))


def set(user_id: int, **values) -> dict:
    """Write any subset of the fields. Values are cleaned; unknown keys are ignored."""
    if not user_id:
        return defaults()
    clean = {key: _clean(key, value) for key, value in values.items() if key in FIELDS}
    if not clean:
        return get(user_id)
    ensure(user_id)
    assignments = ", ".join(f"{key} = ?" for key in clean)
    db.execute(
        f"UPDATE user_prefs SET {assignments}, updated_at = ? WHERE user_id = ?",
        (*clean.values(), db.utcnow(), user_id),
    )
    return get(user_id)


def for_household(household_id: int) -> dict:
    """The household owner's preferences — the ones a bank sync can honour.

    Sync and import run without a request, so they read the household's first user;
    that is the same person the Settings page belongs to on a one-user install and the
    owner on a two-user one.
    """
    row = db.query_one("SELECT id FROM users WHERE household_id = ? ORDER BY id LIMIT 1",
                       (household_id,))
    return get(row["id"]) if row else defaults()


def resolve_theme(user_id: int) -> str:
    """'dark'/'light' for an explicit choice, 'system' when the OS decides."""
    theme = str(get(user_id, "theme") or "dark")
    return theme if theme in {"dark", "light"} else "system"


def privacy_on(user_id: int) -> bool:
    return bool(get(user_id, "privacy"))
