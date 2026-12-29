"""2.0.2 — the estimated net worth history before the first real snapshot.

The series is derived at read time from `account_balances`; `net_worth_snapshots` is
never written. These tests pin the four things that could make the dashed line lie:
continuity at the join, untracked assets held flat, liabilities signed the right way,
and integer cents.
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import db, networth
from app.main import app

PASSWORD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def clean_db():
    db.reset_connections()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(db.config.DB_PATH) + suffix)
        except FileNotFoundError:
            pass
    db.migrate()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def _sign_up(client):
    page = client.get("/setup")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    client.post("/setup", data={"csrf": token, "household": "The Banana Stand", "name": "Alex",
                                "email": "alex@example.com", "password": PASSWORD,
                                "password2": PASSWORD}, follow_redirects=False)


def _household():
    hid = db.execute("INSERT INTO households(name, currency, timezone, buffer_cents, week_start,"
                     " created_at) VALUES ('H','USD','America/New_York',0,6,?)", (db.utcnow(),))
    return hid


def _account(hid, name, kind, cents, include=1, archived=None):
    return db.execute(
        "INSERT INTO accounts(household_id, name, type, currency, current_balance_cents,"
        " is_manual, include_in_net_worth, archived_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,1,?,?,?,?)",
        (hid, name, kind, "USD", cents, include, archived, db.utcnow(), db.utcnow()),
    )


def _balance(account_id, day, cents, source="monarch-history"):
    db.execute("INSERT INTO account_balances(account_id, as_of_date, balance_cents, source,"
               " created_at) VALUES (?,?,?,?,?)", (account_id, day, cents, source, db.utcnow()))


def _snapshot(hid, day, assets, liabilities):
    db.execute("INSERT INTO net_worth_snapshots(as_of_date, household_id, assets_cents,"
               " liabilities_cents, net_cents, created_at) VALUES (?,?,?,?,?,?)",
               (day, hid, assets, liabilities, assets - liabilities, db.utcnow()))


def _fixture():
    hid = _household()
    cash = _account(hid, "Checking", "checking", 400_000)
    house = _account(hid, "House", "real_estate", 50_000_000)
    card = _account(hid, "Card", "credit_card", 200_000)
    _balance(cash, "2024-10-11", 100_000)
    _balance(cash, "2025-01-11", 200_000)
    # A debt recorded negative by the export, as Monarch's was; the estimate owes 200_000.
    _balance(card, "2024-10-11", -150_000)
    _balance(card, "2025-01-11", -200_000)
    # No balance rows at all for the house: it must be held at its known value.
    _snapshot(hid, "2026-11-21", 50_200_000, 200_000)
    return hid, cash, house, card


def test_estimated_history_holds_untracked_assets_flat_and_signs_debts_right():
    hid, cash, house, card = _fixture()
    est = networth.estimated_history(hid)

    assert est["start"] == "2024-10-11"
    assert est["end"] == "2025-01-11"          # the last day the balances cover
    assert est["join"] == "2026-11-21"
    assert est["held_flat"] == 1               # the house
    assert est["accounts"] == 3
    first, last = est["rows"][0], est["rows"][-1]
    # House 50M + cash 100k, minus the 150k owed.
    assert first["assets_cents"] == 50_100_000
    assert first["liabilities_cents"] == 150_000
    assert first["net_cents"] == 49_950_000
    assert last["assets_cents"] == 50_200_000
    assert last["liabilities_cents"] == 200_000
    assert last["net_cents"] == 50_000_000
    assert all(r["estimated"] is True for r in est["rows"])
    assert all(isinstance(r["net_cents"], int) for r in est["rows"])
    # The house never moves, whatever the money accounts do.
    assert first["assets_cents"] - 100_000 == 50_000_000
    assert last["assets_cents"] - 200_000 == 50_000_000


def test_estimated_series_is_continuous_and_never_writes_a_snapshot():
    hid, *_ = _fixture()
    before = db.query_one("SELECT COUNT(*) AS n FROM net_worth_snapshots WHERE household_id = ?",
                          (hid,))["n"]
    est = networth.estimated_history(hid)
    after = db.query_one("SELECT COUNT(*) AS n FROM net_worth_snapshots WHERE household_id = ?",
                         (hid,))["n"]
    assert before == after == 1
    real = networth.series(hid)
    # Strictly older than the first real snapshot: no date is claimed twice.
    assert est["end"] < real[0]["as_of_date"]
    assert est["join"] == real[0]["as_of_date"]
    # Continuous at the join: the last estimated point is the first snapshot's numbers.
    assert est["rows"][-1]["net_cents"] == real[0]["net_cents"]
    assert est["join_gap_cents"] == 0
    days = [r["as_of_date"] for r in est["rows"]] + [r["as_of_date"] for r in real]
    assert days == sorted(days) and len(days) == len(set(days))


def test_archived_and_excluded_accounts_stay_out_of_the_estimate():
    hid, cash, house, card = _fixture()
    _account(hid, "Closed", "savings", 9_000_000, include=1, archived="2025-01-01T00:00:00+00:00")
    _account(hid, "Ignored", "other_asset", 8_000_000, include=0)
    est = networth.estimated_history(hid)
    assert est["accounts"] == 3
    assert est["rows"][-1]["assets_cents"] == 50_200_000   # neither 9M nor 8M added


def test_estimated_chart_splits_the_line_at_the_join_and_keeps_the_real_tail():
    hid, *_ = _fixture()
    est = networth.estimated_history(hid)
    real = networth.series(hid)
    chart = networth.estimated_chart(est, real)
    est_points = chart["est_points"].split()
    real_points = chart["real_points"].split()
    real_only = chart["real_only_points"].split()
    assert len(est_points) == len(est["rows"])
    # The solid line starts on the dashed line's last point, so there is no gap.
    assert real_points[0] == est_points[-1]
    assert real_only[0] == real_points[1]
    assert chart["start"] == est["start"] and chart["join"] == real[0]["as_of_date"]
    assert chart["est_count"] == len(est["rows"])


def test_chart_payload_flags_the_estimated_prefix():
    hid, *_ = _fixture()
    est = networth.estimated_history(hid)
    real = networth.series(hid)
    payload = networth.chart_payload(est["rows"] + real, estimated=len(est["rows"]))
    assert payload["estimated"][:len(est["rows"])] == [True] * len(est["rows"])
    assert payload["estimated"][len(est["rows"]):] == [False] * len(real)
    plain = networth.chart_payload(real)
    assert plain["estimated"] == []


def test_no_snapshot_means_no_estimate():
    hid = _household()
    cash = _account(hid, "Checking", "checking", 100_000)
    _balance(cash, "2024-10-11", 90_000)
    est = networth.estimated_history(hid)
    assert est["rows"] == [] and est["start"] is None


def test_net_worth_page_draws_the_estimate_dashed_and_offers_the_switch(client):
    _sign_up(client)
    hid = db.query_one("SELECT id FROM households")["id"]
    account = db.execute(
        "INSERT INTO accounts(household_id, name, type, currency, current_balance_cents,"
        " is_manual, include_in_net_worth, created_at, updated_at)"
        " VALUES (?, 'Checking', 'checking', 'USD', 500000, 1, 1, ?, ?)",
        (hid, db.utcnow(), db.utcnow()))
    _balance(account, "2024-10-11", 100_000)
    _balance(account, "2025-01-11", 200_000)
    _snapshot(hid, "2026-11-21", 500_000, 0)

    page = client.get("/net-worth")
    assert page.status_code == 200
    html = page.text
    assert "chart-line-est" in html                 # the dashed segment exists
    assert "data-estimated-toggle" in html          # and can be hidden
    assert "Estimated from account balances; untracked assets held flat" in html
    assert 'data-estimated="' in html
    # The dashed line is a prefix of the solid one, not a second series.
    assert html.index("data-est-line") < html.index("data-real-line")
    # Landing on the page with no stored frame shows the history that exists.
    assert "All" in html
    # Numbers did not move: the hero is still the latest real snapshot.
    assert networth.totals(networth.list_accounts(hid))["net"] == 500_000
    assert networth.series(hid)[-1]["net_cents"] == 500_000
