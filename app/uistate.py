"""Per-user view state the server has to know before it paints.

The 2.0 rule: nothing that the server needs is stored in the browser. A collapsed budget
group, the "hide zero rows" switch and a report's last view are all rows here, keyed by
user, so they survive a reload, another browser and the phone.

A missing row reads as the caller's default — callers never branch on "no row".
"""
from __future__ import annotations

import json

from . import db


def get(user_id: int, key: str, default=None):
    """One value; `default` when the user has never written it."""
    if not user_id or not key:
        return default
    row = db.query_one("SELECT value FROM ui_state WHERE user_id = ? AND key = ?",
                       (int(user_id), str(key)))
    return row["value"] if row is not None else default


def get_bool(user_id: int, key: str, default: bool = False) -> bool:
    value = get(user_id, key, None)
    if value is None:
        return bool(default)
    return str(value) in {"1", "true", "on", "yes"}


def set(user_id: int, key: str, value) -> None:
    if not user_id or not key:
        return
    text = "1" if value is True else "0" if value is False else str(value)
    db.execute(
        "INSERT INTO ui_state(user_id, key, value, updated_at) VALUES (?,?,?,?)"
        " ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value,"
        " updated_at = excluded.updated_at",
        (int(user_id), str(key), text, db.utcnow()),
    )


def all_for(user_id: int, prefix: str = "") -> dict[str, str]:
    """Every value whose key starts with `prefix` (one query for a whole page)."""
    if not user_id:
        return {}
    rows = db.query_all("SELECT key, value FROM ui_state WHERE user_id = ? AND key LIKE ?",
                        (int(user_id), (prefix or "") + "%"))
    return {row["key"]: row["value"] for row in rows}


def get_json(user_id: int, key: str, default=None):
    raw = get(user_id, key, None)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def set_json(user_id: int, key: str, value) -> None:
    set(user_id, key, json.dumps(value, separators=(",", ":")))


# ------------------------------------------------------------------ budget keys
COLLAPSE_PREFIX = "budget.collapse."
HIDE_ZERO_KEY = "budget.hide_zero"
GROUP_ROLLOVER_PREFIX = "budget.rollover."


def collapsed(user_id: int) -> dict[str, bool]:
    """``{group name: collapsed}`` for the budget table's group rows."""
    return {key[len(COLLAPSE_PREFIX):]: value == "1"
            for key, value in all_for(user_id, COLLAPSE_PREFIX).items()}


def set_collapsed(user_id: int, group: str, collapsed_state: bool) -> None:
    set(user_id, COLLAPSE_PREFIX + str(group), bool(collapsed_state))


def hide_zero(user_id: int) -> bool:
    return get_bool(user_id, HIDE_ZERO_KEY, False)


def set_hide_zero(user_id: int, value: bool) -> None:
    set(user_id, HIDE_ZERO_KEY, bool(value))
