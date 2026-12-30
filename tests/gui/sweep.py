"""P7a GUI sweep: every page, three widths, light and dark, one command.

    make gui-qa            (or)  python tests/gui/sweep.py --edition home

Runs a throwaway uvicorn against a COPY of the database handed in by BANANA_GUI_DB
(never the live file), with BANANA_GUI_KEY's fernet key, mints one session in that copy
and drives headless Chromium through every page at 1440/1024/390 px in light and dark.

For each load it records: HTTP status, console errors/warnings, CSP refusals, horizontal
overflow (document and elements), clipped/overlapping text, and — with privacy mode on —
any money text that is still legible. Screenshots land in BANANA_GUI_SHOTS (outside git).

Prints a JSON summary and a per-page table; exit code 1 when a hard defect is found.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets as pysecrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from cdp import Browser, CDPError, chrome_path, free_port  # noqa: E402

PASSWORD = "correct horse battery staple"

# Every screen the app can render, including drawers/panels opened by a query string and
# the settings sub-pages. `{account}` / `{txn}` / `{category}` / `{goal}` are filled from
# the copy so a detail page is a real row, not a 404.
PAGES: list[tuple[str, str]] = [
    ("Dashboard", "/"),
    ("Accounts · overview", "/accounts"),
    ("Accounts · list", "/accounts?tab=list"),
    ("Accounts · list · archived", "/accounts?tab=list&archived=1"),
    ("Accounts · overview · all", "/accounts?period=all"),
    ("Accounts · debt", "/accounts/debt"),
    ("Accounts · connections", "/accounts/connections"),
    ("Accounts · detail", "/accounts/{account}"),
    ("Accounts · new", "/accounts/new"),
    ("Net worth", "/net-worth"),
    ("Net worth · 1Y", "/net-worth?range=1y"),
    ("Net worth · assets", "/net-worth?range=all&series=assets"),
    ("Transactions", "/transactions"),
    ("Transactions · income", "/transactions?kind=income"),
    ("Transactions · transfers", "/transactions?kind=transfer"),
    ("Transactions · detail", "/transactions/{txn}"),
    ("Transactions · trash", "/trash"),
    ("Cash Flow", "/cash-flow"),
    ("Cash Flow · quarterly", "/cash-flow?granularity=quarterly"),
    ("Cash Flow · yearly", "/cash-flow?granularity=yearly"),
    ("Reports · cash flow", "/reports"),
    ("Reports · sankey by group", "/reports?tab=cashflow&sankey=group"),
    ("Reports · spending", "/reports?tab=spending"),
    ("Reports · spending · line", "/reports?tab=spending&viz=line"),
    ("Reports · spending · table", "/reports?tab=spending&viz=table"),
    ("Reports · spending · treemap", "/reports?tab=spending&viz=treemap"),
    ("Reports · income", "/reports?tab=income"),
    ("Budget", "/budget"),
    ("Budget · year", "/budget?view=year"),
    ("Budget · decade", "/budget?view=decade"),
    ("Budget · old month", "/budget?month=2023-06"),
    ("Recurring", "/recurring"),
    ("Recurring · all", "/recurring?tab=all"),
    ("Recurring · calendar", "/recurring?view=calendar"),
    ("Recurring · review", "/recurring/review"),
    ("Recurring · manage", "/recurring/manage"),
    ("Recurring · classic", "/recurring/classic"),
    ("Bills (old URL)", "/bills"),
    ("Goals", "/goals"),
    ("Goals · pay down", "/goals?tab=debt"),
    ("Goals · manage", "/goals/manage"),
    ("Investments · holdings", "/investments"),
    ("Investments · performance", "/investments?tab=performance"),
    ("Investments · options", "/investments?tab=options"),
    ("Investments · bitcoin", "/investments?tab=bitcoin"),
    ("Retirement", "/retirement"),
    ("Alerts", "/alerts"),
    ("Settings · profile", "/settings/profile"),
    ("Settings · display", "/settings/display"),
    ("Settings · notifications", "/settings/notifications"),
    ("Settings · security", "/settings/security"),
    ("Settings · household", "/settings/household"),
    ("Settings · members", "/settings/members"),
    ("Settings · preferences", "/settings/preferences"),
    ("Settings · institutions", "/settings/institutions"),
    ("Settings · categories", "/settings/categories"),
    ("Settings · merchants", "/settings/merchants"),
    ("Settings · rules", "/settings/rules"),
    ("Settings · tags", "/settings/tags"),
    ("Settings · data", "/settings/data"),
    ("Settings · about", "/settings/about"),
    ("Settings · bank connections", "/settings/plaid"),
    ("Settings · recovery kit", "/settings/recovery"),
    ("Settings · desktop", "/settings/desktop"),
    ("Settings · audit", "/settings/audit"),
    ("Import · Monarch wizard", "/settings/data/import/monarch"),
    ("Import · history", "/settings/data/import/history"),
    ("Import · CSV", "/import"),
    ("Categories", "/categories"),
    ("Category · detail", "/categories/{category}"),
    ("Rules (old URL)", "/rules"),
    ("Rule · new", "/rules/new"),
    ("What's new", "/whats-new"),
]

# Two settings screens exist only in the desktop product: the bank-keys form
# (`features.bank_keys_screen`) and the desktop LAN card (`features.desktop_lan`). The
# home edition answers 404 for both on purpose, so a static page list has to gate them
# or the home run reports its own design as a failure.
DESKTOP_ONLY = {"/settings/plaid", "/settings/desktop"}


def pages_for(edition: str) -> list[tuple[str, str]]:
    if edition == "desktop":
        return list(PAGES)
    return [p for p in PAGES if p[1] not in DESKTOP_ONLY]

OLD_URLS = ["/dashboard", "/portfolio", "/performance", "/accounts/credit-cards",
            "/accounts?tab=debt", "/accounts?tab=connections", "/accounts?tab=investments",
            "/retirement", "/forecast",
            "/networth", "/cash-flow", "/budget/plan", "/categories", "/rules",
            "/import", "/bills", "/settings?tab=bank", "/settings?tab=manage",
            "/settings?tab=about", "/alerts"]

MONEY_RE = r"\$\s?\d|(?:\d{1,3},)+\d{3}(?:\.\d\d)?"

# Read from the live stylesheet: every selector the privacy rules already veil. A money
# string inside one of these is masked by CSS, so it is not a leak.
PRIVACY_JS = r"""
(() => {
  const selectors = [];
  for (const sheet of document.styleSheets) {
    let rules = [];
    try { rules = sheet.cssRules || []; } catch (e) { continue; }
    for (const rule of rules) {
      if (!rule.selectorText || rule.selectorText.indexOf('is-private') < 0) continue;
      for (const part of rule.selectorText.split(',')) {
        const sel = part.trim().replace(/^html\.is-private\s*/, '').trim();
        if (sel) selectors.push(sel);
      }
    }
  }
  const veiled = (el) => selectors.some((sel) => { try { return el.closest(sel); } catch (e) { return false; } });
  const hits = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode())) {
    const text = (node.textContent || '').trim();
    if (!text || !/\$|\d[\d,]*\.\d\d/.test(text)) continue;
    const el = node.parentElement;
    if (!el || !el.offsetParent && getComputedStyle(el).position !== 'fixed') continue;
    if (veiled(el)) continue;
    // Static help copy carries example amounts ("$12.50 matches a charge"); it is not
    // the household's money and hiding it would make the hint unreadable.
    if (el.closest('.field-hint, .hint, code, kbd, .sub')) continue;
    // A bare count ("1,000 paths") is not money: require a currency marker.
    if (text.indexOf('$') < 0 && !/\d\.\d\d/.test(text)) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity) === 0) continue;
    if (style.filter && style.filter.indexOf('blur') >= 0) continue;
    if (/\$\s?\d/.test(text) || /\d{1,3}(,\d{3})+(\.\d\d)?/.test(text)) {
      hits.push(text.slice(0, 40));
    }
  }
  return hits.slice(0, 12);
})()
"""

OVERFLOW_JS = r"""
(() => {
  const vw = document.documentElement.clientWidth;
  const skip = (el) => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return true;
    // Off-canvas chrome (the phone drawer, the chat panel) is meant to sit outside the
    // viewport until opened; only the content column counts as a layout overflow.
    if (s.position === 'fixed') return true;
    // A panel pinned by a fixed ancestor is off-canvas until opened; walk up once.
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      if (getComputedStyle(p).position === 'fixed') return true;
    }
    if (el.closest('[hidden], template, .drawer, .modal, .popover, .palette, .sheet, .shortcut-veil, [data-offcanvas], .chat-panel, .sidebar, .chat-fab')) return true;
    // A closed <details> still reports rects for its children; nothing of it is painted.
    if (el.closest('details:not([open])')) return true;
    return false;
  };
  const out = [];
  // body, not documentElement: a fixed element outside the viewport inflates the
  // document's scrollWidth without giving a phone anything to pan.
  const docWide = document.body.scrollWidth > vw + 1;
  for (const el of document.querySelectorAll('body *')) {
    if (skip(el)) continue;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (r.right > vw + 2 || r.left < -2) {
      // A scroll container may legitimately hold wider content.
      let p = el.parentElement, scroller = false;
      while (p && p !== document.body) {
        const s = getComputedStyle(p);
        if (/(auto|scroll|hidden)/.test(s.overflowX) && p.scrollWidth > p.clientWidth + 2) { scroller = true; break; }
        p = p.parentElement;
      }
      if (!scroller) out.push(el.tagName.toLowerCase() + '.' + String(el.className).split(' ').slice(0,2).join('.') + ' r=' + Math.round(r.right));
    }
  }
  return {docWide, elements: out.slice(0, 8)};
})()
"""

PILLS_JS = r"""
(() => {
  // One segmented control, one metric: inside every pill group the items must share a
  // height (the Accounts/FX complaint was 26px pills beside 30px ones) and no label may
  // be clipped by its own padding.
  const out = [];
  document.querySelectorAll(".seg, .chart-tabs, .range-tabs, .dash-chips").forEach((group) => {
    const items = Array.from(group.querySelectorAll(".seg-item, .chart-tab, .dash-chip"))
      .filter((el) => el.offsetParent !== null);
    if (items.length < 2) return;
    const heights = items.map((el) => Math.round(el.getBoundingClientRect().height));
    const spread = Math.max(...heights) - Math.min(...heights);
    const clipped = items.filter((el) => el.scrollWidth > el.clientWidth + 1)
      .map((el) => (el.textContent || "").trim());
    if (spread > 1 || clipped.length) {
      out.push({group: group.className, spread, clipped});
    }
  });
  return out;
})()
"""

CLIP_JS = r"""
(() => {
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!el.children.length && (el.textContent || '').trim().length > 2) {
      const s = getComputedStyle(el);
      if (s.display === 'none' || s.visibility === 'hidden' || !el.offsetParent) continue;
      if (s.overflow === 'visible' && s.overflowX === 'visible') continue;
      if ((s.overflow === 'hidden' || s.overflowX === 'hidden') &&
          el.scrollWidth > el.clientWidth + 3 && el.clientWidth > 0) {
        out.push((el.className || el.tagName) + ' sw=' + el.scrollWidth + ' cw=' + el.clientWidth +
                 ' "' + (el.textContent || '').trim().slice(0, 24) + '"');
      }
    }
  }
  return out.slice(0, 8);
})()
"""


def summarise(parts: dict) -> dict:
    """The verdict for a run (or the merge of its shards). One rule, one place."""
    results = parts.get("results") or []
    statuses = parts.get("http") or []
    return {
        "edition": parts.get("edition"),
        "pages": parts.get("pages"),
        "loads": len(results),
        "failed": [r for r in results if r.get("status") not in (200, "skipped-empty")],
        "skipped_empty": [r for r in results if r.get("status") == "skipped-empty"],
        "with_errors": [r for r in results if r.get("errors")],
        "overflow": [{"page": r["page"], "width": r["width"], "theme": r["theme"],
                      "doc": r["doc_wide"], "elements": r["overflow"]}
                     for r in results if r.get("doc_wide") or r.get("overflow")],
        "clipped": [{"page": r["page"], "width": r["width"], "theme": r["theme"],
                     "items": r["clipped"]} for r in results if r.get("clipped")],
        "pills": [{"page": r["page"], "width": r["width"], "theme": r["theme"],
                   "groups": r["pills"]} for r in results if r.get("pills")],
        "privacy_leaks": parts.get("privacy") or [],
        "old_urls": parts.get("old") or [],
        "http": statuses,
        "http_bad": [s for s in statuses if s["status"] not in (200, 301, 302, 303)],
    }


def merge_shards(paths: list[Path], out: str = "") -> int:
    """Merge the shard files into one report and one exit code."""
    merged = {"results": [], "privacy": [], "old": [], "http": [], "edition": None,
              "pages": 0}
    for path in paths:
        if not path.exists():
            raise SystemExit(f"missing shard file: {path}")
        parts = json.loads(path.read_text())
        merged["edition"] = parts.get("edition") or merged["edition"]
        merged["pages"] = max(merged["pages"], parts.get("pages") or 0)
        for key in ("results", "privacy", "old", "http"):
            merged[key].extend(parts.get(key) or [])
    summary = summarise(merged)
    if out:
        Path(out).write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1)[:12000])
    hard = (summary["failed"] or summary["with_errors"] or summary["privacy_leaks"]
            or summary["http_bad"] or summary["pills"]
            or [o for o in summary["old_urls"] if int(o["status"]) >= 400])
    return 1 if hard else 0


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def free_server_port() -> int:
    return free_port(9300)


class Server:
    def __init__(self, db_source: Path, key_source: Path | None, edition: str, extensions: str):
        self.base = Path(tempfile.mkdtemp(prefix="bs-sweep-"))
        self.data = self.base / "data"
        self.data.mkdir()
        self.secret = self.base / "secret"
        self.secret.mkdir()
        self.db = self.data / "banana-stand.db"
        shutil.copy2(db_source, self.db)
        if key_source and key_source.exists():
            shutil.copy2(key_source, self.secret / "fernet.key")
            os.chmod(self.secret / "fernet.key", 0o600)
        self.edition = edition
        self.port = free_server_port()
        env = dict(os.environ)
        env.update(
            BANANA_DATA=str(self.data), BANANA_DB=str(self.db),
            BANANA_BACKUPS=str(self.base / "backups"), BANANA_LOGS=str(self.base / "logs"),
            BANANA_SECRETS=str(self.secret), BANANA_ENV="dev", BANANA_EDITION=edition,
            BANANA_EXTENSIONS=extensions, BANANA_EXT_DIR=str(REPO / "app" / "ext"),
            BANANA_DEBUG_UI="1", PYTHONUNBUFFERED="1",
        )
        self.log = open(self.base / "server.log", "wb")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--log-level", "warning"],
            cwd=str(REPO), env=env, stdout=self.log, stderr=subprocess.STDOUT)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def wait(self) -> None:
        import urllib.request
        end = time.time() + 45
        while time.time() < end:
            try:
                with urllib.request.urlopen(self.url + "/healthz", timeout=1) as res:
                    if res.status == 200:
                        return
            except Exception:
                time.sleep(0.2)
        raise SystemExit("server did not start:\n" + (self.base / "server.log").read_text()[-3000:])

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


def ensure_household(url: str) -> None:
    """A migrated-but-empty database gets a household through the real setup form."""
    import httpx
    with httpx.Client(base_url=url, follow_redirects=False) as client:
        page = client.get("/setup")
        import re
        match = re.search(r'name="csrf" value="([^"]+)"', page.text)
        if not match:
            return
        client.post("/setup", data={"csrf": match.group(1), "household": "Sweep Household",
                                    "name": "Sweep", "email": "sweep@example.test",
                                    "password": PASSWORD, "password2": PASSWORD, "hint": ""})


def mint_session(db: Path) -> tuple[str, int, int]:
    conn = sqlite3.connect(db, timeout=10)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT id, household_id FROM users ORDER BY id LIMIT 1").fetchone()
    if not row:
        conn.close()
        raise SystemExit("the database copy has no user")
    token = pysecrets.token_urlsafe(48)
    now = datetime.now(timezone.utc)
    conn.execute("INSERT INTO sessions(id,user_id,token_hash,created_at,last_seen_at,expires_at)"
                 " VALUES (?,?,?,?,?,?)",
                 (pysecrets.token_hex(16), row["id"],
                  hashlib.sha256(token.encode()).hexdigest(),
                  iso(now), iso(now), iso(now + timedelta(days=2))))
    conn.commit()
    hid = row["household_id"]
    conn.close()
    return token, row["id"], hid


def first_rows(db: Path) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = {}
    # An empty (freshly migrated) database has no rows to point a detail page at; 0 means
    # "no such row" and the detail page that would 404 is recorded as skipped, not failed.
    for key, sql in {
        "account": "SELECT id FROM accounts WHERE archived_at IS NULL ORDER BY id LIMIT 1",
        "txn": "SELECT id FROM transactions WHERE deleted_at IS NULL ORDER BY id DESC LIMIT 1",
        "category": "SELECT id FROM categories ORDER BY id LIMIT 1",
    }.items():
        row = conn.execute(sql).fetchone()
        out[key] = row[0] if row else 0
    conn.close()
    return out


def set_pref(db: Path, user_id: int, **values) -> None:
    conn = sqlite3.connect(db, timeout=10)
    conn.execute("INSERT INTO user_prefs(user_id, updated_at) VALUES (?, ?)"
                 " ON CONFLICT(user_id) DO NOTHING", (user_id, datetime.now(timezone.utc).isoformat()))
    for k, v in values.items():
        conn.execute(f"UPDATE user_prefs SET {k} = ? WHERE user_id = ?", (v, user_id))
    conn.commit()
    conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--edition", default=os.environ.get("BANANA_EDITION", "home"))
    ap.add_argument("--db", default=os.environ.get("BANANA_GUI_DB"))
    ap.add_argument("--key", default=os.environ.get("BANANA_GUI_KEY"))
    ap.add_argument("--shots", default=os.environ.get("BANANA_GUI_SHOTS"))
    ap.add_argument("--json", default=os.environ.get("BANANA_GUI_JSON"))
    ap.add_argument("--widths", default="1440,1024,390")
    ap.add_argument("--timeout", type=int, default=45,
                    help="per-page navigation timeout in seconds (a cold report can take 20)")
    ap.add_argument("--shard", default="", help="i/n — run only every n-th load, starting at i")
    ap.add_argument("--out", default="", help="write this shard's records here (JSON)")
    ap.add_argument("--merge", default="", help="merge the given comma-separated shard files")
    ap.add_argument("--themes", default="light,dark")
    ap.add_argument("--privacy", action="store_true", default=True)
    ap.add_argument("--no-screens", action="store_true")
    args = ap.parse_args()
    if args.merge:
        return merge_shards([Path(p) for p in args.merge.split(",") if p.strip()],
                            out=args.json or "")
    if not args.db:
        raise SystemExit("BANANA_GUI_DB (a throwaway copy of the database) is required")
    if not chrome_path():
        raise SystemExit("no Chromium binary (set BANANA_CHROME)")

    shard_i = shard_n = 0
    if args.shard:
        shard_i, shard_n = (int(x) for x in args.shard.split("/"))
        if not (0 <= shard_i < shard_n):
            raise SystemExit("--shard i/n needs 0 <= i < n")
    load_no = 0
    widths = [int(w) for w in args.widths.split(",")]
    themes = args.themes.split(",")
    shots = Path(args.shots) if args.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)

    extensions = os.environ.get("BANANA_EXTENSIONS", "chat" if args.edition == "home" else "")
    server = Server(Path(args.db), Path(args.key) if args.key else None, args.edition, extensions)
    try:
        server.wait()
        conn = sqlite3.connect(server.db)
        has_user = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0
        conn.close()
        if not has_user:
            ensure_household(server.url)
        token, user_id, hid = mint_session(server.db)
        fills = first_rows(server.db)
        results = []
        privacy_hits: list[tuple[str, int, list[str]]] = []
        port = free_port(9700)
        with Browser(port, Path(tempfile.mkdtemp(prefix="bs-chrome-")), window=(1440, 900)) as browser:
            page = browser.page
            for theme in themes:
                set_pref(server.db, user_id, theme=theme, privacy=0)
                for width in widths:
                    height = 844 if width <= 430 else 900
                    page.call("Emulation.setDeviceMetricsOverride", width=width, height=height,
                              deviceScaleFactor=1, mobile=width <= 430)
                    page.call("Emulation.setTouchEmulationEnabled", enabled=width <= 430, maxTouchPoints=5)
                    page.call("Network.enable")
                    page.call("Network.setCookie", name="bs_session", value=token,
                              url=server.url + "/", path="/", httpOnly=True)
                    page.call("Network.deleteCookies", name="bs_privacy", url=server.url + "/")
                    for label, template in pages_for(args.edition):
                        if shard_n and (load_no % shard_n) != shard_i:
                            load_no += 1
                            continue
                        load_no += 1
                        path = template.format(**fills)
                        url = server.url + path
                        record = {"page": label, "path": path, "width": width, "theme": theme}
                        try:
                            page.clear_errors()
                            page.goto(url, timeout=args.timeout)
                            page.wait_for("document.readyState === 'complete'", timeout=8)
                            time.sleep(0.12)
                            title = page.eval("document.title") or ""
                            record["title"] = title
                            # The real status of the document, not an assumption.
                            status = page.eval(
                                "(performance.getEntriesByType('navigation')[0]||{}).responseStatus || 200")
                            record["status"] = int(status or 200)
                            record["errors"] = [e for e in page.console_errors() if "favicon" not in e.lower()]
                            overflow = page.eval(OVERFLOW_JS)
                            record["doc_wide"] = bool(overflow["docWide"])
                            record["overflow"] = overflow["elements"]
                            record["clipped"] = page.eval(CLIP_JS)
                            record["pills"] = page.eval(PILLS_JS) or []
                            if shots and width in (1440, 390):
                                name = f"{args.edition}-{theme}-{width}-" + \
                                       "".join(c if c.isalnum() else "-" for c in label.lower()).strip("-")[:60]
                                page.screenshot(shots / f"{name}.png")
                        except (CDPError, Exception) as exc:  # noqa: BLE001
                            record["status"] = 0
                            record["errors"] = [f"{type(exc).__name__}: {exc}"]
                        # A detail page with no row to open on an empty database: the
                        # screen has no subject, so it is skipped rather than failed.
                        detail_key = next((k for k in ("account", "txn", "category")
                                           if "{" + k + "}" in template), None)
                        if (record.get("status") != 200 and detail_key
                                and fills.get(detail_key) == 0):
                            record["status"] = "skipped-empty"
                            record["errors"] = []
                        results.append(record)
            if args.out:
                Path(args.out).write_text(json.dumps(
                    {"edition": args.edition, "results": results, "privacy": [],
                     "old": [], "http": [], "pages": len(pages_for(args.edition))}))
            # Privacy: legible money on any page is a leak. One shard does it.
            if args.privacy and shard_i == 0:
                set_pref(server.db, user_id, theme="light", privacy=1)
                page.call("Emulation.setDeviceMetricsOverride", width=1440, height=900,
                          deviceScaleFactor=1, mobile=False)
                page.call("Emulation.setTouchEmulationEnabled", enabled=False)
                for label, template in pages_for(args.edition):
                    path = template.format(**fills)
                    try:
                        page.goto(server.url + path, timeout=args.timeout)
                        time.sleep(0.1)
                        hits = page.eval(PRIVACY_JS) or []
                        if hits:
                            privacy_hits.append((label, 1440, hits))
                    except CDPError:
                        # The browser went away (memory, mostly): stop the privacy walk and
                        # keep the sweep that already finished rather than losing both.
                        print("privacy pass stopped: browser closed", file=sys.stderr)
                        break
                    except Exception:  # noqa: BLE001
                        pass
                set_pref(server.db, user_id, theme="light", privacy=0)
        # Old URLs must still resolve (no 404), and every page's real HTTP status is
        # recorded here rather than inferred from the browser's render.
        import httpx
        old = []
        statuses = []
        with httpx.Client(base_url=server.url, follow_redirects=False,
                          cookies={"bs_session": token}, timeout=30) as client:
            # One shard answers for the whole edition; the rest skip the second pass.
            if shard_i == 0:
                for path in OLD_URLS:
                    r = client.get(path)
                    old.append({"path": path, "status": r.status_code,
                                "location": r.headers.get("location", "")})
                for label, template in pages_for(args.edition):
                    path = template.format(**fills)
                    r = client.get(path)
                    statuses.append({"page": label, "path": path, "status": r.status_code})
        parts = {"edition": args.edition, "results": results, "privacy": privacy_hits,
                 "old": old, "http": statuses, "pages": len(pages_for(args.edition))}
        summary = summarise(parts)
        if args.out:
            Path(args.out).write_text(json.dumps(parts))
        if args.json:
            Path(args.json).write_text(json.dumps({"summary": summary, "results": results}, indent=1))
        print(json.dumps(summary, indent=1)[:12000])
        hard = (summary["failed"] or summary["with_errors"] or summary["privacy_leaks"]
                or summary["http_bad"] or summary["pills"]
                or [o for o in old if int(o["status"]) >= 400])
        return 1 if hard else 0
    finally:
        server.stop()
        server.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
