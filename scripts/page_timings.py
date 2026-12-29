"""Time every main page: cold, then ten warm loads. Prints a table (ms).

    python scripts/page_timings.py --url http://127.0.0.1:8093 --db data/banana-stand.db

The session is minted in the database you point at and deleted before the script
exits, so run it against a COPY unless you are timing a deployed build you own.
No page is written to: every request is a GET.
"""
from __future__ import annotations

import argparse
import hashlib
import secrets
import sqlite3
import statistics
import time
from datetime import datetime, timedelta, timezone

import httpx

PAGES = [
    ("Dashboard", "/"),
    ("Accounts", "/accounts"),
    ("Net worth", "/net-worth"),
    ("Transactions", "/transactions"),
    ("Cash Flow", "/cash-flow"),
    ("Reports", "/reports"),
    ("Reports · spending", "/reports?tab=spending"),
    ("Budget", "/budget"),
    ("Budget · year", "/budget?view=year"),
    ("Recurring", "/recurring"),
    ("Goals", "/goals"),
    ("Investments", "/investments"),
    ("Forecasting", "/forecasting"),
    ("Settings · profile", "/settings/profile"),
    ("Settings · merchants", "/settings/merchants"),
    ("Settings · rules", "/settings/rules"),
    ("Settings · data", "/settings/data"),
    ("What's new", "/whats-new"),
]

TARGET_MS = 300.0


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def mint(db_path: str) -> tuple[str, str]:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
    if not row:
        raise SystemExit("no user in that database")
    token = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO sessions(id,user_id,token_hash,created_at,last_seen_at,expires_at)"
                 " VALUES (?,?,?,?,?,?)",
                 (secrets.token_hex(16), row["id"], token_hash, iso(now), iso(now),
                  iso(now + timedelta(days=1))))
    conn.commit()
    conn.close()
    return token, token_hash


def drop(db_path: str, token_hash: str) -> None:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
    conn.commit()
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8093")
    ap.add_argument("--db", required=True)
    ap.add_argument("--repeats", type=int, default=10)
    args = ap.parse_args()

    token, token_hash = mint(args.db)
    rows = []
    slow = []
    try:
        with httpx.Client(base_url=args.url, cookies={"bs_session": token},
                          follow_redirects=False, timeout=60) as client:
            for label, path in PAGES:
                times = []
                cold = None
                for i in range(args.repeats + 1):
                    started = time.perf_counter()
                    resp = client.get(path)
                    elapsed = (time.perf_counter() - started) * 1000
                    if i == 0:
                        cold = elapsed
                    else:
                        times.append(elapsed)
                    if resp.status_code != 200:
                        raise SystemExit(f"{path} answered {resp.status_code}")
                warm = statistics.median(times)
                rows.append((label, path, cold, warm, max(times)))
                if warm > TARGET_MS:
                    slow.append(label)
    finally:
        drop(args.db, token_hash)

    print(f"{'page':24} {'cold ms':>8} {'warm ms':>8} {'max ms':>8}  path")
    for label, path, cold, warm, worst in rows:
        flag = "  SLOW" if warm > TARGET_MS else ""
        print(f"{label:24} {cold:8.0f} {warm:8.1f} {worst:8.0f}  {path}{flag}")
    print(f"\n{len(rows)} pages · target warm < {TARGET_MS:.0f} ms · "
          f"{len(slow)} over target")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
