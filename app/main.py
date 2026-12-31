"""The Banana Stand — Phase 0 application shell."""
from __future__ import annotations

import calendar
import csv
import io
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone

import httpx
from logging.handlers import RotatingFileHandler
from typing import Any

from markupsafe import Markup, escape
from urllib.parse import parse_qsl, quote, urlencode
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware

from . import (acctviews, alerts, bitcoin, budgets, cashflow, categories, config, csv_import,
               dashboard, db, extensions, forecast, forecasting, goals, investing, maintenance,
               market, monarch_import, money, nav, networth, notify, performance, plaid,
               plaid_sync, portfolio,
               prefs, quotes, recview, recovery, recurring, reports, retirement, rules, search,
               spend,
               security, settings_store, txledger, txns, uistate, updates)

# ---------------------------------------------------------------- logging
logger = logging.getLogger("banana")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    # A windowed PyInstaller build has no stderr; StreamHandler(None) would raise
    # inside emit for every record.
    if sys.stderr is not None:
        _stdout = logging.StreamHandler()
        _stdout.setFormatter(_fmt)
        logger.addHandler(_stdout)
    try:
        _file = RotatingFileHandler(
            config.LOG_DIR / "app.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8"
        )
        _file.setFormatter(_fmt)
        logger.addHandler(_file)
    except OSError:
        pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    applied = db.migrate()
    if applied:
        logger.info("applied migrations: %s", ", ".join(applied))
    # Desktop installs keep Plaid keys in the database, not a .env file.
    settings_store.plaid_bootstrap()
    # A key that cannot open the stored bank tokens means a restore moved the database
    # but not the key. Say so at startup; nothing may rewrite a token from here.
    unreadable, total = plaid.undecryptable_tokens()
    if total and unreadable == total:
        logger.error("SECRET KEY PROBLEM: %s of %s stored bank tokens cannot be decrypted "
                     "with %s. Sync and link writes stay disabled until the key is restored.",
                     unreadable, total, config.SECRET_DIR / "fernet.key")
    try:
        for row in db.query_all("SELECT id FROM households"):
            networth.recalc(row["id"])
            txns.ensure_system_categories(row["id"])
            if config.features()["updater"] and updates.enabled(row["id"]):
                updates.refresh_async(row["id"])
    except Exception:  # noqa: BLE001
        logger.exception("net worth startup snapshot failed")
    try:
        moved = dashboard.normalise_saved_layouts()
        if moved:
            logger.info("dashboard layouts normalised for %s household(s)", moved)
    except Exception:  # noqa: BLE001
        logger.exception("dashboard layout normalisation failed")
    logger.info("banana stand %s ready on %s", config.VERSION, config.DB_PATH)
    yield


app = FastAPI(title=config.APP_NAME, version=config.VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")
templates = Jinja2Templates(directory=str(config.TEMPLATES_DIR))
# The frozen app cannot pick up edited templates; skip the per-render mtime checks.
templates.env.auto_reload = not getattr(sys, "frozen", False)
# Private extensions (the household's chat panel) mount themselves here. The public
# repository ships none, and every page must render without them.
extensions.load(app, templates)
def _money_span(cents, **kwargs):
    """Every amount in the UI wears the same hook, so privacy mode can blur all of them."""
    return Markup(f'<span class="mny">{escape(money.format_money(cents, **kwargs))}</span>')


templates.env.filters["money"] = _money_span
templates.env.filters["money_plain"] = money.format_money  # for attributes/titles
templates.env.filters["money_input"] = money.money_input   # editable fields, integer cents
# A compact money cell ($1.2k) that still wears the privacy hook — axis labels do not,
# and a blurred chart beside a legible figure is the one leak privacy mode cannot have.
templates.env.filters["money_compact"] = lambda cents: Markup(
    f'<span class="mny">{escape(money.axis_label(int(cents or 0)))}</span>')
templates.env.filters["pct"] = money.format_percent


def _urlencode_qs(values) -> Markup:
    """`&a=1&b=2` for the filter keys a page carries through its own links."""
    if not values:
        return Markup("")
    clean = {key: value for key, value in dict(values).items() if value}
    return Markup(("&" + escape(urlencode(clean))) if clean else "")


templates.env.filters["urlencode_qs"] = _urlencode_qs


def evaluate_alerts(household_id: int):
    from . import alerts as _alerts
    return _alerts.evaluate(household_id)


def _request_alerts(request: Request, household_id: int) -> list[dict]:
    """Alerts for the bell, evaluated once per request (Home also draws them)."""
    cached = getattr(request.state, "alerts_cached", None)
    if cached is not None:
        return cached
    try:
        items = alerts.evaluate(household_id)
    except Exception:  # a bell must never take a page down
        logger.warning("alert evaluation failed", exc_info=True)
        items = []
    request.state.alerts_cached = items
    return items


def _initials(display_name: str | None) -> str:
    parts = [part for part in (display_name or "").split() if part][:2]
    return "".join(part[0].upper() for part in parts) or "·"


def _badges(household_id: int) -> dict:
    """Nav badges. Recurring-to-review is the one count that earns a dot today."""
    try:
        row = db.query_one(
            "SELECT COUNT(*) AS n FROM recurring WHERE household_id = ? AND status = 'suggested'",
            (household_id,))
        return {"recurring": int(row["n"]) if row else 0}
    except Exception:
        return {}


def _day_label(dt) -> str:
    """'Nov 24' — the percent-dash day directive is glibc-only and raises on Windows."""
    return f"{dt.strftime('%b')} {dt.day}"


def _date_label(value: str) -> str:
    try:
        return _day_label(datetime.strptime(value, "%Y-%m-%d"))
    except (TypeError, ValueError):
        return value


def _date_label_year(value: str) -> str:
    """'Nov 24, 2025' — for windows that cross a year boundary."""
    try:
        dt = datetime.strptime(value, "%Y-%m-%d")
        return f"{_day_label(dt)}, {dt.year}"
    except (TypeError, ValueError):
        return value


def _relative_date(value: str) -> str:
    """Human distance from today: 'today', 'in 5 days', '3 days ago'."""
    if not value:
        return ""
    try:
        target = datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return str(value)
    delta = (target - db.local_today()).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "tomorrow"
    if delta == -1:
        return "yesterday"
    if 0 < delta < 31:
        return f"in {delta} days"
    if -31 < delta < 0:
        return f"{-delta} days ago"
    return _day_label(target)


def _local_dt(value: str) -> str:
    """UTC timestamps rendered in the household's timezone."""
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value or "")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(ZoneInfo(config.TIMEZONE))
    hour = local.hour % 12 or 12
    return f"{_day_label(local)}, {hour}:{local.minute:02d} {local.strftime('%p')}"


templates.env.filters["datefmt"] = _date_label
templates.env.filters["datefmt_year"] = _date_label_year
templates.env.filters["localdt"] = _local_dt
templates.env.filters["datelong"] = lambda d: f"{d:%b} {d.day}, {d.year}"
templates.env.filters["reldate"] = _relative_date
templates.env.filters["usd"] = lambda v: money.format_money(int(round(float(v or 0) * 100)))
templates.env.filters["btc"] = lambda v: money.format_btc(v)


# ---------------------------------------------------------------- middleware
@app.middleware("http")
async def harden(request: Request, call_next):
    csrf = request.cookies.get("bs_csrf")
    issued = None
    if not csrf:
        csrf = security.new_csrf_token()
        issued = csrf
    request.state.csrf = csrf

    response = await call_next(request)

    if request.url.path.startswith("/static/") and response.status_code in (200, 304):
        if request.query_params.get("v"):
            # Every asset URL carries the app version, so this is safe forever.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers.setdefault("Cache-Control", "public, max-age=3600")

    if issued:
        response.set_cookie(
            "bs_csrf",
            issued,
            max_age=config.SESSION_DAYS * 86400,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            path="/",
        )
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: https://*.plaid.com; style-src 'self'; "
        "script-src 'self' https://cdn.plaid.com; font-src 'self'; "
        "connect-src 'self' https://cdn.plaid.com https://*.plaid.com; "
        "frame-src https://cdn.plaid.com https://*.plaid.com; "
        "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
    if config.is_production():
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# ---------------------------------------------------------------- helpers
def _cookie_secure(request: Request) -> bool:
    """Secure whenever the browser reached us over TLS, proxied or not."""
    if config.is_production():
        return True
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def safe_next(value: str | None, fallback: str = "/transactions") -> str:
    """Only same-site absolute paths. Blocks //evil.com, /\\evil.com and control characters."""
    if not value:
        return fallback
    value = value.strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return fallback
    if any(ord(ch) < 0x20 for ch in value):
        return fallback
    return value


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def redirect(url: str, status: int = 303) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=status)


def set_session_cookie(response, request: Request, token: str, days: int | None = None) -> None:
    days = days or config.SESSION_DAYS
    response.set_cookie(
        "bs_session",
        token,
        max_age=days * 86400,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        path="/",
    )


def start_session(request: Request, user_id: int, days: int | None = None) -> str:
    """Create a session row and return the opaque token for the cookie."""
    days = days or config.SESSION_DAYS
    token = security.new_session_token()
    now_dt = datetime.now(timezone.utc)
    db.execute(
        "INSERT INTO sessions(id, user_id, token_hash, created_at, last_seen_at, expires_at, ip, user_agent)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (
            secrets.token_hex(16),
            user_id,
            security.hash_token(token),
            now_dt.isoformat(timespec="seconds"),
            now_dt.isoformat(timespec="seconds"),
            (now_dt + timedelta(days=days)).isoformat(timespec="seconds"),
            client_ip(request),
            request.headers.get("user-agent", "")[:300],
        ),
    )
    return token


_NO_USER = object()


def current_user(request: Request) -> dict[str, Any] | None:
    cached = getattr(request.state, "user_cached", _NO_USER)
    if cached is not _NO_USER:
        return cached
    token = request.cookies.get("bs_session")
    if not token:
        request.state.user_cached = None
        return None
    row = db.query_one(
        """
        SELECT s.id AS session_id, s.expires_at, u.id, u.email, u.display_name,
               u.household_id, h.name AS household_name, h.buffer_cents
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        JOIN households h ON h.id = u.household_id
        WHERE s.token_hash = ?
        """,
        (security.hash_token(token),),
    )
    if row is None:
        request.state.user_cached = None
        return None
    if row["expires_at"] <= db.utcnow():
        db.execute("DELETE FROM sessions WHERE id = ?", (row["session_id"],))
        request.state.user_cached = None
        return None
    user = dict(row)
    request.state.user_cached = user
    return user


def require_user(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def has_users() -> bool:
    return db.count("users") > 0


def _landing(household_id: int) -> str:
    """Where a fresh sign-in goes: the setup wizard in a desktop install, else Home."""
    if config.features()["setup_wizard"] and not settings_store.get(
            household_id, "desktop_setup_done", False):
        return "/setup/connect"
    return "/"


def _prefill_handle() -> str:
    """The one household's handle, for the sign-in page (the app asks for a password, not a name).

    Only the sign-in name is rendered; the hash never leaves the database.
    """
    if not config.features()["login_prefill"]:
        return ""
    rows = db.query_all("SELECT email FROM users LIMIT 2")
    return rows[0]["email"] if len(rows) == 1 and rows[0]["email"] else ""


def _feature(name: str) -> None:
    """A route belonging to one edition answers 404 in the other: registered, but inert."""
    if not config.features().get(name):
        raise HTTPException(status_code=404)



def audit(action: str, request: Request, user: dict | None = None, **meta) -> None:
    try:
        db.execute(
            "INSERT INTO audit_log(household_id, user_id, action, meta_json, ip, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                (user or {}).get("household_id"),
                (user or {}).get("id"),
                action,
                json.dumps(meta, separators=(",", ":")),
                client_ip(request),
                db.utcnow(),
            ),
        )
    except Exception:  # audit must never break a request
        logger.exception("audit write failed for %s", action)


def csrf_ok(request: Request, token: str) -> bool:
    return security.constant_time_equal(request.cookies.get("bs_csrf", ""), token)


def render(request: Request, template: str, status_code: int = 200, **ctx):
    now = db.local_now()
    hour = now.hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")
    base = {
        "request": request,
        "app_name": config.APP_NAME,
        "version": config.VERSION,
        "asset_v": config.ASSET_V,
        "csrf": getattr(request.state, "csrf", ""),
        "user": current_user(request),
        "now": now,
        "greeting": greeting,
        "year": now.year,
        # Templates branch on the edition's switches, never on a bare edition name.
        "features": config.features(),
        "edition": config.EDITION,
    }
    base["key_problem"] = bool(base["user"]) and not plaid.tokens_readable()
    owner = base["user"]
    if owner:
        base["update_notice"] = updates.notice(owner["household_id"])
    base.update(_shell_context(request, owner))
    base.update(ctx)
    return templates.TemplateResponse(request, template, base, status_code=status_code)


# ---------------------------------------------------------------- shell context
SETTINGS_SECTION_KEYS = tuple(
    item["key"] for group in nav.SETTINGS_SECTIONS for item in group["items"]
) + ("bank", "about", "phone", "updates")


def _shell_context(request: Request, user: dict | None) -> dict:
    """Everything the frame needs before the first paint: nav, theme, privacy, bell.

    Rendered server-side (never localStorage) so the sidebar state, the theme and the
    privacy veil are already correct in the delivered HTML.
    """
    path = request.url.path
    query = dict(request.query_params)
    if not user:
        return {
            "prefs": prefs.defaults(), "theme": "dark", "theme_pref": "dark",
            "is_private": request.cookies.get("bs_privacy") == "1",
            "nav_items": [], "strip_items": [], "active_key": "", "initials": "",
            "bell_alerts": [], "bell_unread": 0, "settings_sections": nav.SETTINGS_SECTIONS,
            "settings_key": "", "debug_ui": _debug_ui(),
        }
    hid = user["household_id"]
    pref = prefs.get(user["id"])
    privacy = bool(pref["privacy"]) or request.cookies.get("bs_privacy") == "1"
    badges = _badges(hid)
    items = _request_alerts(request, hid)
    read = set()
    if items:
        keys = [item["key"] for item in items]
        marks = ",".join("?" for _ in keys)
        try:
            rows = db.query_all(
                f"SELECT alert_key FROM alert_reads WHERE user_id = ? AND alert_key IN ({marks})",
                (user["id"], *keys))
            read = {row["alert_key"] for row in rows}
        except Exception:
            read = set()
    for item in items:
        item["read"] = item["key"] in read
    return {
        "prefs": pref,
        "theme": pref["theme"] if pref["theme"] in {"dark", "light"} else "system",
        "theme_pref": pref["theme"],
        "is_private": privacy,
        "nav_items": nav.nav_for(path, query, badges),
        "strip_items": nav.strip_for(path, query),
        "active_key": nav.active_key(path, query),
        "initials": _initials(user.get("display_name")),
        "bell_alerts": items[:8],
        "bell_unread": sum(1 for item in items if not item["read"]),
        "settings_sections": nav.SETTINGS_SECTIONS,
        "settings_key": "",
        "debug_ui": _debug_ui(),
    }


def _debug_ui() -> bool:
    """The styleguide is a developer surface: never on the household's live server.

    A production run shows it only when explicitly asked (BANANA_DEBUG_UI=1); the home
    edition hides it even in a development run, because that server is the household's
    own app. Tests and a desktop source checkout see it.
    """
    return debug_ui_allowed(
        edition=config.EDITION,
        production=config.is_production(),
        under_pytest="pytest" in sys.modules,
        override=os.environ.get("BANANA_DEBUG_UI") == "1",
    )


def debug_ui_allowed(*, edition: str, production: bool, under_pytest: bool, override: bool) -> bool:
    """The rule as a pure function, so the live-server case is testable."""
    if override:
        return True
    if production:
        return False
    if under_pytest:
        return True
    return edition != "home"


def month_progress() -> dict[str, Any]:
    now = db.local_now()
    days = calendar.monthrange(now.year, now.month)[1]
    pct = round(now.day / days * 100)
    return {"pct": pct, "label": now.strftime("%B").upper(), "day": now.day, "days": days}


# ---------------------------------------------------------------- routes
def _refresh_btc(household_id: int) -> None:
    """Re-price BTC accounts before a page that shows dollars (cached 60s)."""
    try:
        bitcoin.recompute(household_id)
    except Exception:  # a price hiccup must never break a page
        logger.warning("bitcoin refresh failed", exc_info=True)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    if not has_users():
        return redirect("/setup")
    user = current_user(request)
    if user is None:
        return redirect("/login")
    _refresh_btc(user["household_id"])
    # The notification thresholds are cheap and idempotent; evaluating here means the
    # bell is honest even on a day with no bank sync.
    try:
        notify.evaluate(user["household_id"])
    except Exception:
        logger.warning("notification evaluation failed", exc_info=True)
    data = dashboard.page_data(user, config.EDITION,
                               range_key=(request.query_params.get("range") or "1m"),
                               series_key=(request.query_params.get("series") or "net"))
    accounts = networth.list_accounts(user["household_id"])
    return render(
        request,
        "dashboard.html",
        **data,
        alert_counts=alerts.counts(_request_alerts(request, user["household_id"])),
        month=month_progress(),
        setup_pending=config.features()["setup_wizard"] and not settings_store.get(
            user["household_id"], "desktop_setup_done", False),
        account_count=len(accounts),
        transaction_count=db.count("transactions"),
        first_run=not accounts,
    )


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if has_users():
        return redirect("/login")
    return render(request, "setup.html")


@app.post("/setup", response_class=HTMLResponse)
def setup_submit(
    request: Request,
    csrf: str = Form(""),
    household: str = Form("The Banana Stand"),
    name: str = Form(...),
    email: str = Form(""),
    password: str = Form(...),
    password2: str = Form(...),
    hint: str = Form(""),
):
    if has_users():
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return render(request, "setup.html", status_code=400, error="Session expired. Try again.", form={"household": household, "name": name})

    name = " ".join(name.split())[:40]
    if not security.valid_name(name):
        return render(request, "setup.html", status_code=400,
                      error="Your name needs 2-40 characters: letters, digits, spaces, dots, dashes or apostrophes.",
                      form={"household": household, "name": name, "hint": hint})
    # The UI sends only a name; API callers may still supply an explicit handle.
    email = security.normalize_login(email or name)
    if password != password2:
        return render(request, "setup.html", status_code=400, error="The two passwords don't match.", form={"household": household, "name": name, "hint": hint})
    problem = security.password_problem(password)
    if problem:
        return render(request, "setup.html", status_code=400, error=problem, form={"household": household, "name": name, "hint": hint})
    problem = security.hint_problem(hint)
    if problem:
        return render(request, "setup.html", status_code=400, error=problem, form={"household": household, "name": name, "hint": hint})

    now = db.utcnow()
    with db.session_scope() as conn:
        cur = conn.execute(
            "INSERT INTO households(name, currency, timezone, buffer_cents, week_start, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (household.strip() or config.APP_NAME, "USD", config.TIMEZONE, 150000, 6, now),
        )
        household_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO users(household_id, email, display_name, password_hash, password_hint, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (household_id, email, name.strip(), security.hash_password(password),
             security.clean_hint(hint) or None, now),
        )
        user_id = int(cur.lastrowid or 0)
        if not user_id:
            raise HTTPException(status_code=500, detail="Could not create the account.")

    audit("setup.completed", request, {"household_id": household_id, "id": user_id, "email": email})
    logger.info("household created: %s", household_id)
    # Sign the new owner straight in: the login page is for later visits, not the setup flow.
    token = start_session(request, user_id)
    response = redirect("/setup/connect" if config.features()["setup_wizard"] else "/")
    set_session_cookie(response, request, token)
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, created: int = 0):
    if not has_users():
        return redirect("/setup")
    if current_user(request):
        return redirect("/")
    remembered = request.cookies.get("bs_last_user", "") or _prefill_handle()
    return render(request, "login.html", created=bool(created), email=remembered, remember=bool(remembered))


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    csrf: str = Form(""),
    email: str = Form(...),
    password: str = Form(...),
    remember: str = Form(""),
):
    if not csrf_ok(request, csrf):
        return render(request, "login.html", status_code=400, error="Session expired. Try again.",
                      email=email, remember=bool(remember))
    email = security.normalize_login(email)
    ip = client_ip(request)

    if security.throttle.blocked(ip, email):
        wait = security.throttle.retry_after(ip, email)
        return render(
            request,
            "login.html",
            status_code=429,
            error=f"Too many attempts. Try again in {max(1, wait // 60)} minutes.",
            email=email,
            remember=bool(remember),
        )

    row = db.query_one(
        "SELECT id, household_id, email, display_name, password_hash FROM users WHERE email = ?",
        (email,),
    )
    if row is None or not security.verify_password(row["password_hash"], password):
        security.throttle.fail(ip, email)
        audit("login.failed", request, {"id": row["id"] if row else None, "household_id": row["household_id"] if row else None}, email=email)
        return render(request, "login.html", status_code=401, error="Email or password is incorrect.",
                      email=email, remember=bool(remember))

    security.throttle.reset(ip, email)
    keep = bool(remember)
    days = config.REMEMBER_DAYS if keep else config.SESSION_DAYS
    token = start_session(request, row["id"], days)
    db.execute("UPDATE users SET last_login_at = ?, failed_logins = 0 WHERE id = ?", (db.utcnow(), row["id"]))
    audit("login.success", request, dict(row))

    response = redirect(_landing(row["household_id"]))
    set_session_cookie(response, request, token, days)
    if keep:
        # Pre-fill the name next time. The session itself is what keeps them in.
        response.set_cookie(
            "bs_last_user", email,
            max_age=config.REMEMBER_DAYS * 86400,
            httponly=True, samesite="lax", secure=_cookie_secure(request), path="/",
        )
    else:
        response.delete_cookie("bs_last_user", path="/")
    return response


@app.post("/login/hint")
def login_hint(request: Request, csrf: str = Form(""), handle: str = Form("")):
    """The user's own hint, for the sign-in page.

    It is stored in clear text by design: it has to be readable before anyone is
    signed in. Anyone who can open the app can read it, so the UI warns against
    putting the password in it.
    """
    if not csrf_ok(request, csrf):
        return JSONResponse({"hint": ""}, status_code=400)
    if not has_users():
        return JSONResponse({"hint": ""}, status_code=404)
    row = db.query_one(
        "SELECT password_hint FROM users WHERE email = ?",
        (security.normalize_login(handle),),
    )
    return JSONResponse({"hint": (row["password_hint"] or "") if row else ""})


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    user = current_user(request)
    if not csrf_ok(request, csrf):
        # A cross-site POST must not be able to sign the browser out.
        return redirect("/" if user else "/login")
    token = request.cookies.get("bs_session")
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (security.hash_token(token),))
    if user:
        audit("logout", request, user)
    response = redirect("/login")
    response.delete_cookie("bs_session", path="/")
    return response


@app.get("/healthz")
def healthz():
    ok = True
    try:
        db.query_one("SELECT 1")
    except Exception:
        ok = False
    return JSONResponse(
        {
            "status": "ok" if ok else "degraded",
            "app": "banana-stand",
            "edition": config.EDITION,
            "desktop": config.EDITION == "desktop",
            "extensions": list(extensions.loaded()),
            "key_ok": plaid.tokens_readable(),
            "db": "ok" if ok else "error",
            "version": config.VERSION,
            "last_sync_at": None,
            "counts": {"users": db.count("users"), "accounts": db.count("accounts"), "transactions": db.count("transactions")},
        }
    )


# ---------------------------------------------------------------- accounts
def _require_or_redirect(request: Request):
    return current_user(request)


def _account_form_error(request, status: int, error: str, form: dict[str, str]):
    return render(
        request,
        "account_new.html",
        status_code=status,
        error=error,
        form=form,
        types=networth.ACCOUNT_TYPES,
        type_groups=networth.TYPE_GROUPS,
    )


@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, archived: int = 0, type: str = "", owner: str = "",
                  status: str = "", sort: str = "order", direction: str = "asc",
                  edit: int = 0, chart: str = "net", period: str = "", group: str = "",
                  tab: str = ""):
    """Accounts, as five tabs: Overview, the ledger list, Investments, Debt, Connections.

    This route renders the first two and forwards the rest. Old deep links keep working:
    `?archived=1`, `?type=`, `?status=hidden`, `?edit=1` and `?sort=` are list view state
    and land on the list, while a bare `/accounts` (or the hero's own `?period=`/`?chart=`)
    is the Overview. `?tab=` names the tab explicitly.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    wanted = (tab or "").strip().lower()
    if wanted in {"debt", "credit-cards", "cards"}:
        return redirect("/accounts/debt", status=302)
    if wanted in {"connections", "institutions"}:
        return redirect("/accounts/connections", status=302)
    if wanted in {"investments", "portfolio", "holdings"}:
        return redirect("/investments", status=302)
    if wanted in {"performance"}:
        return redirect("/investments?tab=performance", status=302)
    if wanted in {"overview", "list"}:
        acct_tab = wanted
    else:
        # A view-state parameter means the household is looking at the ledger itself.
        list_keys = ("type", "owner", "status", "archived", "edit", "sort", "direction",
                     "q", "group")
        acct_tab = "list" if any(request.query_params.get(k) not in (None, "", "0")
                                 for k in list_keys) else "overview"
    _refresh_btc(hid)
    accounts = networth.list_accounts(hid, include_archived=bool(archived))
    # Archived accounts stay visible when asked for, but never count toward the balance sheet.
    live = [a for a in accounts if not a["archived_at"]]
    archived_accounts = [a for a in accounts if a["archived_at"]]
    archived_total = db.query_one(
        "SELECT COUNT(*) AS n FROM accounts WHERE household_id = ? AND archived_at IS NOT NULL",
        (hid,),
    )["n"]

    period = acctviews.period_key(period)
    chart = chart if chart in {key for key, _ in acctviews.CHART_KEYS} else "net"
    sort = sort if sort in {key for key, _ in acctviews.SORTS} else "order"
    direction = "desc" if str(direction).lower() == "desc" else "asc"
    win = acctviews.window(hid, period)
    members = networth.household_members(hid)
    freshness = portfolio.account_freshness(hid)
    totals = networth.totals(live)
    excluded = networth.excluded(live)
    series = acctviews.account_series(hid, [int(a["id"]) for a in live])

    # Type/owner narrow the cards (and therefore their totals); the hidden switch only
    # narrows the rows. Totals always include a hidden account, because hiding is a list
    # preference and net worth is not.
    scoped = live
    if type:
        scoped = [a for a in scoped if acctviews.group_for(a.get("type")) == type
                  or a.get("type") == type]
    if owner not in ("", None):
        scoped = [a for a in scoped if str(a.get("owner_person") or 0) == str(owner)]
    cards = acctviews.group_cards(
        hid, scoped, win, sort=sort, direction=direction,
        collapsed={key[len("accounts.collapse."):]: value == "1"
                   for key, value in uistate.all_for(user["id"], "accounts.collapse.").items()},
        freshness=freshness, series=series,
    )
    health = acctviews.health(hid, live, freshness)
    attention_ids = {r["id"] for r in health["rows"] if r["behind"]
                     or r["status"] not in (None, "good")}
    status = (status or "").strip().lower()
    if status == "hidden":
        for card in cards:
            card["hidden_count"] = sum(1 for a in card["accounts"] if a.get("hidden"))
            card["accounts"] = [a for a in card["accounts"] if a.get("hidden")]
    elif status == "attention":
        for card in cards:
            card["hidden_count"] = sum(1 for a in card["accounts"] if a.get("hidden"))
            card["accounts"] = [a for a in card["accounts"]
                                if int(a["id"]) in attention_ids or not a.get("include_in_net_worth")]
    elif status == "manual":
        for card in cards:
            card["hidden_count"] = sum(1 for a in card["accounts"] if a.get("hidden"))
            card["accounts"] = [a for a in card["accounts"] if not a.get("plaid_item_id")]
    elif status == "excluded":
        for card in cards:
            card["hidden_count"] = sum(1 for a in card["accounts"] if a.get("hidden"))
            card["accounts"] = [a for a in card["accounts"] if not a.get("include_in_net_worth")]
    else:
        for card in cards:
            card["hidden_count"] = sum(1 for a in card["accounts"] if a.get("hidden"))
            card["accounts"] = [a for a in card["accounts"] if not a.get("hidden")]
    # A card with nothing left to list but a real total (all its accounts are hidden)
    # still shows, with the total and its "N hidden" line. One with no rows and no money
    # is noise under a filter.
    cards = [c for c in cards if c["accounts"] or (c["total_cents"] and c["hidden_count"])]
    if group:
        cards = [c for c in cards if c["key"] == group]

    # The chart on the Overview is the same component the Dashboard and Net worth pages
    # draw: one payload builder, one set of pills, one crosshair, one estimated prefix.
    # It also fetches the performance line itself — no caller passes `perf` any more, so no
    # surface can offer the Performance pill and hand the chart nothing to draw.
    nwchart = networth.chart_view(
        hid, period, series=chart, base="/accounts", range_param="period",
        series_param="chart", extra={"tab": "overview"}, width=1100, height=260)
    base_qs = {"sort": sort, "direction": direction, "period": period, "chart": chart,
               "type": type, "owner": owner, "status": status,
               "archived": "1" if archived else "", "tab": acct_tab}
    sort_links = []
    for key, label in acctviews.SORTS:
        flip = "desc" if (sort == key and direction == "asc") else "asc"
        sort_links.append({"key": key, "label": label, "active": key == sort,
                           "direction": flip,
                           "href": "/accounts?" + acctviews.view_qs(
                               base_qs, sort=key, direction=flip, edit="")})
    return render(
        request,
        "accounts.html",
        accounts=accounts,
        live=live,
        totals=totals,
        excluded=excluded,
        archived_view=bool(archived),
        archived_accounts=archived_accounts,
        archived_total=archived_total,
        cards=cards,
        acct_tab=acct_tab,
        nwchart=nwchart,
        chart_key=chart,
        sort_links=sort_links,
        edit_href="/accounts?" + acctviews.view_qs(base_qs, edit="0" if edit else "1"),
        period=period,
        periods=acctviews.PERIODS,
        win=win,
        attribution=acctviews.attribution(hid, win, live),
        summary=acctviews.summary(live, cards),
        health=health,
        attachment_ids=attention_ids,
        filters={"type": type, "owner": owner, "status": status},
        filters_active=bool(type or owner or status),
        sort=sort,
        direction=direction,
        sorts=acctviews.SORTS,
        edit=bool(edit),
        members=members,
        owners=[{"id": 0, "label": "Shared"}] + [
            {"id": i + 1, "label": name} for i, name in enumerate(members)],
        types=networth.ACCOUNT_TYPES,
        type_groups=networth.GROUP_ORDER if False else acctviews.GROUP_ORDER,
        group_labels=acctviews.GROUP_LABELS,
        synced=request.query_params.get("synced"),
        failed=request.query_params.get("failed"),
        sync_message=request.query_params.get("message", ""),
        error=request.query_params.get("error", ""),
    )


@app.get("/accounts/export.csv")
def accounts_export(request: Request):
    """Every balance on the sheet, as a file — the same labels the page prints."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    accounts = networth.list_accounts(hid)

    def _safe(value) -> str:
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in acctviews.csv_rows(hid, accounts):
        writer.writerow([_safe(cell) for cell in row])
    writer.writerow([])
    totals = networth.totals(accounts)
    writer.writerow(["Assets", money.cents_to_decimal(totals["assets"])])
    writer.writerow(["Liabilities", money.cents_to_decimal(totals["liabilities"])])
    writer.writerow(["Net worth", money.cents_to_decimal(totals["net"])])
    audit("accounts.exported", request, user, rows=len(accounts))
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="banana-stand-accounts.csv"'},
    )


@app.post("/accounts/sync-all")
def accounts_sync_all(request: Request, csrf: str = Form(""), next: str = Form("/accounts")):
    """Refresh every connection once, stop nothing, and report what came back.

    This is the existing per-Item sync in a loop. It never creates, removes or re-links an
    Item: a bank that needs a sign-in is counted as failed and the page links to
    Settings → Institutions, where the household reconnects it in Plaid's update mode.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/accounts?error=csrf")
    hid = user["household_id"]
    items = db.query_all("SELECT * FROM plaid_items WHERE household_id = ? ORDER BY created_at", (hid,))
    synced = 0
    failed = 0
    messages: list[str] = []
    for row in items:
        try:
            summary = plaid_sync.sync_item(hid, dict(row))
        except Exception:  # one bank must not stop the rest
            logger.warning("sync-all failed for item %s", row["id"], exc_info=True)
            summary = {"error": "unexpected"}
        if summary.get("error"):
            failed += 1
            messages.append(f"{row['institution_name'] or 'Institution'}: {summary['error']}")
        else:
            synced += 1
    audit("plaid.sync_all", request, user, items=len(items), synced=synced, failed=failed)
    if not items:
        message = "No bank connections to sync yet."
    else:
        message = f"Synced {synced} connection{'' if synced == 1 else 's'}"
        if failed:
            message += f" · {failed} need attention"
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True, "synced": synced, "failed": failed,
                             "items": len(items), "message": message, "detail": messages[:4]})
    return redirect(f"/accounts?synced={synced}&failed={failed}&message=" + quote(message))


@app.post("/accounts/collapse")
def accounts_collapse(request: Request, csrf: str = Form(""), group: str = Form(""),
                      collapsed: str = Form("0")):
    """Remember a type card's collapsed state — a row, never localStorage."""
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False}, status_code=401)
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "csrf"}, status_code=400)
    if group not in acctviews.GROUP_LABELS:
        return JSONResponse({"ok": False, "error": "group"}, status_code=400)
    uistate.set(user["id"], "accounts.collapse." + group,
                str(collapsed) in ("1", "true", "on"))
    return JSONResponse({"ok": True, "group": group,
                         "collapsed": uistate.get_bool(user["id"], "accounts.collapse." + group)})


@app.post("/accounts/order")
def accounts_order(request: Request, csrf: str = Form(""), ids: str = Form("")):
    """Drag-reorder inside a type card. `accounts.display_order` is the only store."""
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False}, status_code=401)
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "csrf"}, status_code=400)
    hid = user["household_id"]
    wanted = []
    for part in str(ids or "").split(","):
        part = part.strip()
        if part.isdigit():
            wanted.append(int(part))
    if not wanted:
        return JSONResponse({"ok": False, "error": "no accounts"}, status_code=400)
    owned = {r["id"] for r in db.query_all(
        "SELECT id FROM accounts WHERE household_id = ?", (hid,))}
    for position, account_id in enumerate(wanted):
        if account_id in owned:
            db.execute("UPDATE accounts SET display_order = ? WHERE id = ? AND household_id = ?",
                       (position, account_id, hid))
    audit("accounts.reordered", request, user, count=len(wanted))
    return JSONResponse({"ok": True, "count": len(wanted)})


@app.post("/accounts/{account_id}/hidden")
def account_hidden(request: Request, account_id: int, csrf: str = Form(""),
                   hidden: str = Form("1"), next: str = Form("/accounts")):
    """Hide or unhide an account in the list. Net worth is untouched."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    account = networth.get_account(user["household_id"], account_id)
    if account is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        return redirect("/accounts?error=csrf")
    value = 1 if str(hidden) in ("1", "true", "on", "yes") else 0
    db.execute("UPDATE accounts SET hidden = ?, updated_at = ? WHERE id = ? AND household_id = ?",
               (value, db.utcnow(), account_id, user["household_id"]))
    audit("account.hidden", request, user, account_id=account_id, hidden=bool(value))
    target = next if str(next).startswith("/accounts") else "/accounts"
    return redirect(target)


@app.post("/accounts/{account_id}/move")
def account_move(request: Request, account_id: int, csrf: str = Form(""),
                 direction: str = Form("up"), next: str = Form("/accounts?edit=1")):
    """Keyboard/no-JS reorder: swap display_order with the neighbour in the same card."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    account = networth.get_account(hid, account_id)
    if account is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        return redirect("/accounts?error=csrf")
    peers = [a for a in networth.list_accounts(hid)
             if acctviews.group_for(a["type"]) == acctviews.group_for(account["type"])]
    order = [int(a["id"]) for a in peers]
    if account_id in order:
        index = order.index(account_id)
        swap = index - 1 if direction == "up" else index + 1
        if 0 <= swap < len(order):
            order[index], order[swap] = order[swap], order[index]
            for position, aid in enumerate(order):
                db.execute("UPDATE accounts SET display_order = ? WHERE id = ? AND household_id = ?",
                           (position, aid, hid))
            audit("accounts.moved", request, user, account_id=account_id, direction=direction)
    target = next if str(next).startswith("/accounts") else "/accounts?edit=1"
    return redirect(target)


@app.get("/accounts/new", response_class=HTMLResponse)
def account_new_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(request, "account_new.html", types=networth.ACCOUNT_TYPES,
                  type_groups=networth.TYPE_GROUPS, form={})


@app.post("/accounts", response_class=HTMLResponse)
def account_create(
    request: Request,
    csrf: str = Form(""),
    type: str = Form(""),
    name: str = Form(""),
    institution: str = Form(""),
    mask: str = Form(""),
    balance: str = Form(""),
    credit_limit: str = Form(""),
    include_net: str = Form(""),
    include_budget: str = Form(""),
    include_portfolio: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    form = {"type": type, "name": name, "institution": institution, "mask": mask,
            "balance": balance, "credit_limit": credit_limit, "include_net": include_net,
            "include_budget": include_budget, "include_portfolio": include_portfolio}
    if not csrf_ok(request, csrf):
        return _account_form_error(request, 400, "Session expired. Try again.", form)
    if type not in networth.TYPE_LABELS:
        return _account_form_error(request, 400, "Pick an account type.", form)
    if not name.strip():
        return _account_form_error(request, 400, "Give the account a name.", form)
    units_sats = None
    if networth.is_bitcoin(type):
        units_sats = money.parse_btc(balance)
        if units_sats is None:
            return _account_form_error(request, 400, "Enter a bitcoin amount, like 0.125.", form)
        price = bitcoin.price_cents()
        if not price:
            return _account_form_error(
                request, 503,
                "The bitcoin price feed is unavailable, so the dollar value cannot be set. "
                "Nothing was saved — try again in a minute.", form)
        cents = bitcoin.usd_cents(units_sats, price)
    else:
        cents = money.parse_money(balance)
        if cents is None:
            return _account_form_error(request, 400, "That balance doesn't look like a number.", form)
    limit_cents = None
    if credit_limit.strip():
        limit_cents = money.parse_money(credit_limit)
        if limit_cents is None or limit_cents < 0:
            return _account_form_error(request, 400, "That credit limit doesn't look right.", form)
    mask_digits = "".join(ch for ch in mask if ch.isdigit())[-4:]

    now = db.utcnow()
    today = db.local_today().isoformat()
    with db.session_scope() as conn:
        cur = conn.execute(
            """INSERT INTO accounts(household_id, institution, name, mask, type, currency,
                    current_balance_cents, credit_limit_cents, include_in_net_worth,
                    include_in_budget, include_in_portfolio, is_manual, manual_balance_as_of,
                    created_at, updated_at, units_sats, owner_person)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
            (user["household_id"], institution.strip() or None, name.strip(), mask_digits or None,
             type, "USD", cents, limit_cents, 1 if include_net else 0,
             1 if include_budget else 0,
             1 if include_portfolio and networth.TYPE_GROUPS[type] == "asset" else 0,
             1, today, now, now, units_sats),
        )
        account_id = cur.lastrowid
        conn.execute(
            "INSERT INTO account_balances(account_id, as_of_date, balance_cents, available_cents, source, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (account_id, today, cents, None, "manual", now),
        )
    networth.recalc(user["household_id"])
    audit("account.created", request, user, account_id=account_id, type=type)
    return redirect(f"/accounts/{account_id}?created=1")


@app.get("/accounts/credit-cards")
def credit_cards_page(request: Request):
    """The payoff history is part of the Debt tab now. Must be declared before
    /accounts/{account_id}, or the int path swallows it."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return redirect("/accounts/debt", status=301)


@app.get("/accounts/debt", response_class=HTMLResponse)
def accounts_debt_page(request: Request):
    """Debt: the cards, the loans and the payoff history on one screen.

    The payoff chart used to be the only way into the portfolio; it is a leaf here, and
    Investments is its own tab.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    _refresh_btc(hid)
    cards, loans = [], []
    for account in networth.list_accounts(hid):
        if account["archived_at"]:
            continue
        row = dict(account)
        row["utilization"] = acctviews.utilization(row)
        if row["type"] == "credit_card":
            cards.append(row)
        elif row["is_liability"]:
            loans.append(row)
    card_total = sum(abs(int(a["current_balance_cents"] or 0)) for a in cards)
    loan_total = sum(abs(int(a["current_balance_cents"] or 0)) for a in loans)
    return render(
        request,
        "account_debt.html",
        acct_tab="debt",
        cards=cards,
        loans=loans,
        card_total=card_total,
        loan_total=loan_total,
        debt_total=card_total + loan_total,
        cc=performance.credit_cards(hid),
    )


@app.get("/accounts/connections", response_class=HTMLResponse)
def accounts_connections_page(request: Request):
    """Connections: which banks feed the sheet, what is stale, and where the recovery kit is.

    Read-only on purpose. Every mutation (reconnect, enable holdings, remove) stays in
    Settings → Institutions, which owns the Plaid slot rules; nothing here relinks a bank.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    _refresh_btc(hid)
    live = [a for a in networth.list_accounts(hid) if not a["archived_at"]]
    freshness = portfolio.account_freshness(hid)
    return render(
        request,
        "account_connections.html",
        acct_tab="connections",
        items=_plaid_items(hid),
        health=acctviews.health(hid, live, freshness),
        plaid_ready=plaid.configured(),
    )


@app.get("/accounts/{account_id}", response_class=HTMLResponse)
def account_detail(request: Request, account_id: int, created: int = 0, archived: int = 0):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    _refresh_btc(user["household_id"])
    account = networth.get_account(user["household_id"], account_id)
    if account is None:
        raise HTTPException(status_code=404)
    history = db.query_all(
        "SELECT as_of_date, balance_cents, source FROM account_balances"
        " WHERE account_id = ? ORDER BY as_of_date DESC LIMIT 24",
        (account_id,),
    )
    return render(
        request,
        "account_detail.html",
        account=account,
        history=[dict(r) for r in history],
        created=bool(created),
        archived_view=bool(archived),
        types=networth.ACCOUNT_TYPES,
        members=networth.household_members(user["household_id"]),
        btc_price=bitcoin.price_cents() if account.get("units_sats") is not None else None,
    )


@app.post("/accounts/{account_id}/balance")
def account_set_balance(
    request: Request,
    account_id: int,
    csrf: str = Form(""),
    balance: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    account = networth.get_account(user["household_id"], account_id)
    if account is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        return redirect(f"/accounts/{account_id}?error=balance")
    today = db.local_today().isoformat()
    if networth.is_bitcoin(account["type"]):
        units_sats = money.parse_btc(balance)
        if units_sats is None:
            return redirect(f"/accounts/{account_id}?error=balance")
        price = bitcoin.price_cents()
        if not price:
            # Writing $0 here would value the position at nothing until the next good
            # fetch; refuse the edit instead and leave the last good balance alone.
            return redirect(f"/accounts/{account_id}?error=price")
        cents = bitcoin.usd_cents(units_sats, price)
        db.execute(
            "UPDATE accounts SET current_balance_cents = ?, units_sats = ?, manual_balance_as_of = ?,"
            " updated_at = ? WHERE id = ?",
            (cents, units_sats, today, db.utcnow(), account_id),
        )
    else:
        cents = money.parse_money(balance)
        if cents is None:
            return redirect(f"/accounts/{account_id}?error=balance")
        db.execute(
            "UPDATE accounts SET current_balance_cents = ?, manual_balance_as_of = ?, updated_at = ?"
            " WHERE id = ?",
            (cents, today, db.utcnow(), account_id),
        )
    networth.record_balance(account_id, cents, today)
    networth.recalc(user["household_id"])
    audit("account.balance", request, user, account_id=account_id, cents=cents)
    return redirect(f"/accounts/{account_id}")


@app.post("/accounts/{account_id}/edit")
def account_edit(
    request: Request,
    account_id: int,
    csrf: str = Form(""),
    name: str = Form(""),
    institution: str = Form(""),
    mask: str = Form(""),
    type: str = Form(""),
    credit_limit: str = Form(""),
    include_net: str = Form(""),
    include_budget: str = Form(""),
    include_portfolio: str = Form(""),
    tax_treatment: str = Form(""),
    owner_person: str = Form("1"),
    display_name: str = Form(""),
    next: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    account = networth.get_account(user["household_id"], account_id)
    if account is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        return redirect(f"/accounts/{account_id}")
    if not name.strip() or type not in networth.TYPE_LABELS:
        return redirect(f"/accounts/{account_id}?error=fields")
    limit_cents = money.parse_money(credit_limit) if credit_limit.strip() else None
    if credit_limit.strip() and (limit_cents is None or limit_cents < 0):
        return redirect(f"/accounts/{account_id}?error=fields")
    # A BTC account's truth is its satoshi quantity. Switching an existing account
    # into Bitcoin preserves today's dollar value by buying sats at the live price.
    units_sats = account.get("units_sats")
    cents = account["current_balance_cents"]
    if networth.is_bitcoin(type):
        price = bitcoin.price_cents()
        if not units_sats and price:
            units_sats = bitcoin.sats_for_cents(cents, price)
        if units_sats and price:
            cents = bitcoin.usd_cents(units_sats, price)
    else:
        units_sats = None
    tax = tax_treatment if tax_treatment in retirement.TAX_TREATMENTS else ""
    # 0 = Shared (the household's default), 1/2 = the two people. The retirement engine
    # reads 0 as person 1, which is the RMD behaviour an unassigned account already had.
    owner = int(owner_person) if owner_person in ("0", "1", "2") else 0
    # A display name is what every screen prints; blank means "use the bank's name".
    display = display_name.strip()[:60] or None
    db.execute(
        """UPDATE accounts SET name = ?, institution = ?, mask = ?, type = ?, credit_limit_cents = ?,
               include_in_net_worth = ?, include_in_budget = ?, include_in_portfolio = ?,
               current_balance_cents = ?, units_sats = ?, tax_treatment = ?, owner_person = ?,
               display_name = ?, updated_at = ?
               WHERE id = ?""",
        (name.strip(), institution.strip() or None,
         ("".join(ch for ch in mask if ch.isdigit())[-4:] or None), type, limit_cents,
         1 if include_net else 0,
         1 if include_budget else 0,
         1 if include_portfolio and networth.TYPE_GROUPS[type] == "asset" else 0,
         cents, units_sats, tax, owner, display, db.utcnow(), account_id),
    )
    networth.recalc(user["household_id"])
    audit("account.edited", request, user, account_id=account_id)
    # An inline edit on the sheet posts `next` so the row you just renamed stays in view;
    # the account's own page is still the default for every other caller.
    target = next if str(next).startswith("/accounts") and not str(next).startswith("/accounts/") else ""
    return redirect(target or f"/accounts/{account_id}")


@app.post("/accounts/{account_id}/archive")
def account_archive(request: Request, account_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/accounts/{account_id}")
    db.execute("UPDATE accounts SET archived_at = ?, updated_at = ? WHERE id = ? AND household_id = ?",
               (db.utcnow(), db.utcnow(), account_id, user["household_id"]))
    networth.recalc(user["household_id"])
    audit("account.archived", request, user, account_id=account_id)
    return redirect("/accounts")


@app.post("/accounts/{account_id}/restore")
def account_restore(request: Request, account_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/accounts?archived=1")
    db.execute("UPDATE accounts SET archived_at = NULL, updated_at = ? WHERE id = ? AND household_id = ?",
               (db.utcnow(), account_id, user["household_id"]))
    networth.recalc(user["household_id"])
    audit("account.restored", request, user, account_id=account_id)
    return redirect(f"/accounts/{account_id}")


@app.get("/net-worth", response_class=HTMLResponse)
def net_worth_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    _refresh_btc(hid)
    accounts = networth.list_accounts(hid)
    # The chosen frame sticks: a click writes the cookie, a plain nav reads it back.
    frame = (request.query_params.get("range") or request.cookies.get("nw_range") or "30d").lower()
    # A household whose balance history reaches further back than its snapshots should
    # land on the frame that shows it, not on a 30-day window that hides the point.
    estimate = networth.estimated_history(hid)
    if not request.query_params.get("range") and not request.cookies.get("nw_range") \
            and estimate["rows"]:
        frame = "all"
    win = networth.window(hid, frame)
    rows = win["rows"] if win else []
    # Dashes for any frame whose start is older than the first snapshot — 1Y and 2Y as
    # well as All, now that the estimate reaches back through the transaction ledger.
    estimated = networth.estimate_for_window(estimate, win)
    est_rows = [r for r in estimate["rows"]
                if rows and r["as_of_date"] < rows[0]["as_of_date"]] if estimated else []
    net_rows = (est_rows + rows) if estimated else rows
    # One chart payload for every surface that draws net worth. Cached closes only: this page
    # can sit open all day, and `investing.warm()` refreshes the price cache in the background.
    nwchart = networth.chart_view(
        hid, win["key"] if win else "1m",
        series=(request.query_params.get("series") or "net").lower(),
        base="/net-worth", series_param="series", width=640, height=160, perf_fetch=False)
    response = render(
        request,
        "net_worth.html",
        nwchart=nwchart,
        accounts=accounts,
        groups=networth.group_by_institution(accounts),
        totals=networth.totals(accounts),
        series=rows,
        change=win,
        ranges=networth.RANGES,
        range_tabs=networth.range_tabs(hid, win["key"] if win else "30d", estimate),
        range_key=win["key"] if win else "30d",
        chart=networth.sparkline_points(rows),
        charts=networth.chart_geometry(rows) if len(rows) > 1 else {},
        chart_data=networth.chart_payload(rows),
        net_chart_data=networth.chart_payload(net_rows, estimated=len(net_rows) - len(rows) if estimated else 0),
        estimate=estimate,
        estimated=estimated,
        estimate_note=networth.ESTIMATE_NOTE,
        first=rows[0] if rows else None,
    )
    response.set_cookie("nw_range", win["key"] if win else "30d", max_age=60 * 60 * 24 * 365,
                        httponly=True, samesite="lax")
    return response



# ---------------------------------------------------------------- transactions
# Every query parameter the ledger has ever understood, plus the P2 ones. Old URLs keep
# working: `merchant`, `tag`, `account_id`, `category_id`, `pending` and `kind` are read
# exactly as before, and the new multi-selects accept the same single value.
FILTER_KEYS = (
    "q", "account_id", "category_id", "group_id", "merchant", "merchants", "tag", "tags",
    "from", "to", "pending", "kind", "owner", "amount_min", "amount_max", "reviewed",
    "hidden", "notes", "attachments", "split", "recurring", "needs_review",
    "uncategorized",
)


def _tx_filters(request: Request) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in FILTER_KEYS:
        value = (request.query_params.get(key) or "").strip()
        if value:
            out[key] = value
    return out


def _qs(filters: dict[str, str], **extra) -> str:
    parts = list(filters.items()) + [(k, v) for k, v in extra.items() if v not in (None, "")]
    return urlencode(parts)


def _tab_filters(tab: str, filters: dict[str, str]) -> dict[str, str]:
    """The tab is a filter, not a different page: one predicate, one set of totals."""
    out = dict(filters)
    if tab == "review":
        out["needs_review"] = "1"
    elif tab == "pending":
        out["pending"] = "1"
    elif tab == "splits":
        out["split"] = "1"
    elif tab == "transfers":
        out["kind"] = "transfer"
    elif tab == "hidden":
        out["hidden"] = "1"
    else:
        out.setdefault("hidden", "0")
    return out


def _ledger_state(request: Request, user: dict) -> dict[str, Any]:
    """Parse the ledger URL into the state every part of the page shares."""
    hid = user["household_id"]
    filters = _tx_filters(request)
    tab = txledger.tab_from(request.query_params.get("tab"), filters)
    columns = txledger.columns_from(request.query_params.get("columns"))
    sort, direction = txledger.sort_from(request.query_params.get("sort"),
                                         request.query_params.get("dir"))
    preset = (request.query_params.get("range") or "").strip()
    if preset not in {key for key, _ in txledger.RANGE_PRESETS}:
        # No explicit window: the household's own default range is the view.
        if not (filters.get("from") or filters.get("to")):
            preset = str(prefs.get(user["id"], "default_range") or "this_month")
        else:
            preset = "custom"
    if preset != "custom":
        start, end = txledger.range_for(preset)
        filters.pop("from", None)
        filters.pop("to", None)
        if start and end:
            filters["from"], filters["to"] = start, end
    applied = _tab_filters(tab, filters)
    return {"hid": hid, "filters": filters, "applied": applied, "tab": tab, "columns": columns,
            "sort": sort, "direction": direction, "preset": preset}


def _state_qs(state: dict[str, Any], **extra) -> str:
    """The URL for a control: filters + the view's own shape, never a stale page."""
    parts: list[tuple[str, str]] = [
        (k, v) for k, v in state["filters"].items()
        if state["preset"] == "custom" or k not in ("from", "to")
    ]
    parts.append(("range", "custom" if state["preset"] == "custom" else state["preset"]))
    if state["tab"] != "all":
        parts.append(("tab", state["tab"]))
    if state["sort"] != "date":
        parts.append(("sort", state["sort"]))
    if state["direction"] != "desc":
        parts.append(("dir", state["direction"]))
    if list(state["columns"]) != list(txledger.DEFAULT_COLUMNS):
        parts.append(("columns", ",".join(state["columns"])))
    parts += [(k, str(v)) for k, v in extra.items() if v not in (None, "")]
    return urlencode(parts)


@app.get("/transactions", response_class=HTMLResponse)
def transactions_page(request: Request, page: int = 0, added: int = 0):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    txns.ensure_system_categories(hid)

    # A saved view is a query string; applying one is a redirect, so the URL stays the
    # single source of truth (shareable, bookmarkable, no localStorage).
    view_id = (request.query_params.get("view") or "").strip()
    if view_id.isdigit():
        saved = txledger.get_view(hid, int(view_id))
        if saved:
            # Applying a view is a redirect to its query string, so the URL stays the
            # source of truth. A one-shot marker (the save confirmation) rides along.
            params = dict(parse_qsl(saved["query"]))
            if request.query_params.get("saved_view"):
                params["saved_view"] = "1"
            target = urlencode(params)
            return redirect(f"/transactions?{target}" if target else "/transactions")

    state = _ledger_state(request, user)
    filters, applied = state["filters"], state["applied"]
    per_page = int(prefs.get(user["id"], "page_size") or txns.PER_PAGE)
    result = txns.list_transactions(hid, applied, page=max(0, page), per_page=per_page,
                                    sort=state["sort"], direction=state["direction"])
    accounts = networth.list_accounts(hid)
    spend_group = (request.query_params.get("group") or "auto").strip()

    open_id = (request.query_params.get("open") or "").strip()
    open_txn = None
    prev_id = next_id = None
    if open_id.isdigit():
        open_txn = txns.get_transaction(hid, int(open_id))
        if open_txn is not None:
            prev_id, next_id = txledger.neighbour_ids(hid, applied, open_txn,
                                                      state["sort"], state["direction"])

    counts = {key: txns.list_transactions(hid, _tab_filters(key, filters), per_page=1)["total"]
              for key, _ in txledger.TABS}
    tab_hrefs = {key: "/transactions?" + _state_qs({**state, "tab": key})
                 for key, _ in txledger.TABS}
    range_hrefs = {}
    for key, _ in txledger.RANGE_PRESETS:
        if key == "custom":
            range_hrefs[key] = "#"
            continue
        trimmed = {k: v for k, v in state["filters"].items() if k not in ("from", "to")}
        range_hrefs[key] = "/transactions?" + _state_qs({**state, "filters": trimmed, "preset": key})
    facet_keys = ("q", "category_id", "merchant", "merchants", "account_id", "tag", "tags", "owner",
                  "amount_min", "amount_max", "reviewed", "hidden", "notes", "attachments", "split",
                  "recurring", "kind")
    filter_count = sum(1 for key in facet_keys if filters.get(key))

    return render(
        request,
        "transactions.html",
        filters=filters,
        applied=applied,
        tab=state["tab"],
        tabs=txledger.TABS,
        tab_counts=counts,
        tab_hrefs=tab_hrefs,
        range_hrefs=range_hrefs,
        filter_count=filter_count,
        columns=state["columns"],
        all_columns=txledger.COLUMNS,
        sort=state["sort"],
        direction=state["direction"],
        sort_options=txledger.SORTS,
        preset=state["preset"],
        preset_label=txledger.range_label(state["preset"]),
        presets=txledger.RANGE_PRESETS,
        # Two-sided cash flow for every filter that can contain income — a filter narrows
        # the bars, never the chart's shape. Only a Transfers filter hides the card.
        spend=txns.spend_series(hid, applied, spend_group,
                                split_income=applied.get("kind") != "transfer"),
        spend_group=spend_group,
        result=result,
        groups=(txledger.group_by_day(result["rows"]) if state["sort"] == "date" else
                [{"day": None, "label": "", "total_cents": sum(r["amount_cents"] for r in result["rows"]),
                  "rows": result["rows"]}]),
        emoji_for=txledger.emoji_for,
        group_slug=txledger.group_slug,
        owner_label=lambda person: txledger.owner_label(hid, person),
        panel=txledger.panel(hid, applied),
        # `summary` is gone: the panel above is the one money readout on the page, and
        # computing a second one would be a second answer waiting to disagree.
        facets=txledger.facets(hid),
        category_groups=txledger.category_groups(hid),
        categories=txns.list_categories(hid),
        filter_categories=txns.categories_in_use(hid),
        accounts=accounts,
        tags=txns.list_tags(hid),
        views=txledger.list_views(hid),
        members=txledger.member_rows(hid),
        duplicates=txledger.possible_duplicates(hid),
        # The banner is dismissible until the duplicate list changes size: one row per
        # user in `ui_state`, so it stays dismissed on every device and never hides a
        # *new* problem.
        dupes_dismissed=_as_int(uistate.get(user["id"], "tx.dupes_dismissed", "")),
        open_txn=open_txn,
        open_id=int(open_id) if open_id.isdigit() else None,
        prev_id=prev_id,
        next_id=next_id,
        open_activity=txledger.activity(hid, open_txn["id"]) if open_txn else [],
        open_attachments=txledger.attachments_for(open_txn["id"]) if open_txn else [],
        goal_rows=goals.list_goals(hid),
        # A transfer with no opposite leg is money that moved but has no counterpart here;
        # say so where the transfers are listed instead of hiding it.
        unmatched=txns.unmatched_transfers(hid) if applied.get("kind") == "transfer" else None,
        qs=_state_qs(state),
        state_qs=_state_qs(state),
        today=txns.today_iso(),
        added=bool(added),
        new_txn_open=request.query_params.get("panel") == "new-txn",
        # Tri-state: `summary=1` open, `summary=0` closed, absent = the default (open on a
        # desktop, closed on a phone — the stylesheet decides, so there is no flash).
        summary_state=(request.query_params.get("summary")
                       if request.query_params.get("summary") in ("0", "1") else "auto"),
        summary_open=request.query_params.get("summary") != "0",
        default_account=accounts[0]["id"] if accounts else None,
    )


@app.post("/transactions/dupes/dismiss")
def transactions_dupes_dismiss(request: Request, csrf: str = Form(""), count: str = Form(""),
                               next: str = Form("/transactions")):
    """Hide the duplicate-merchant banner until the list changes size.

    A database row per user, not a browser flag: the same person on the phone should not
    read the banner twice. Storing the *count* means a new duplicate brings it back.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/transactions?error=csrf")
    if str(count).isdigit():
        uistate.set(user["id"], "tx.dupes_dismissed", int(count))
    if _wants_json(request):
        return JSONResponse({"ok": True, "dismissed": count})
    return redirect(safe_next(next, "/transactions"))


@app.post("/transactions")
def transaction_create(
    request: Request,
    csrf: str = Form(""),
    account_id: str = Form(""),
    posted_on: str = Form(""),
    direction: str = Form("out"),
    amount: str = Form(""),
    merchant: str = Form(""),
    category_id: str = Form(""),
    notes: str = Form(""),
    tags: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/transactions?error=csrf")
    hid = user["household_id"]
    account = networth.get_account(hid, int(account_id)) if account_id.isdigit() else None
    if account is None:
        return redirect("/transactions?error=account")
    cents = money.parse_money(amount)
    if cents is None or cents == 0 or not merchant.strip():
        return redirect("/transactions?error=fields")
    try:
        day = date.fromisoformat(posted_on).isoformat()
    except ValueError:
        day = txns.today_iso()
    signed = -abs(cents) if direction != "in" else abs(cents)
    cat = int(category_id) if category_id.isdigit() and txns.category_owned(hid, category_id) else None
    txn_id = txns.create(hid, account["id"], day, signed, merchant, category_id=cat,
                         notes=notes or None)
    if tags.strip():
        txns.set_tags(hid, txn_id, tags.split(","))
    txledger.log(hid, txn_id, user["id"], "created", f"{money.format_money(signed)}")
    audit("txn.created", request, user, txn_id=txn_id, cents=signed)
    return redirect("/transactions?added=1")


@app.post("/transactions/bulk")
def transactions_bulk(
    request: Request,
    csrf: str = Form(""),
    ids: list[str] = Form([]),
    action: str = Form(""),
    op: str = Form(""),
    value: str = Form(""),
    bulk_category: str = Form(""),
    bulk_merchant: str = Form(""),
    bulk_tags: str = Form(""),
    next: str = Form("/transactions"),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/transactions?error=csrf")
    clean_ids = [int(i) for i in ids if str(i).isdigit()]
    action = (op or action).strip()
    # The bulk bar posts a dedicated field per action so an untouched (hidden) input can
    # never win; `value` stays for the old form and for direct posts.
    chosen = {"category": bulk_category, "merchant": bulk_merchant,
              "tag": bulk_tags, "tag_add": bulk_tags, "tag_remove": bulk_tags}.get(action)
    value = (chosen if chosen not in (None, "") else value) or ""
    undo_ids: list[int] = []
    if action == "delete" and clean_ids:
        # Only the rows that are actually live will change; the undo banner must offer
        # exactly those back, not every id that was posted.
        marks = ",".join("?" for _ in clean_ids)
        undo_ids = [r["id"] for r in db.query_all(
            f"SELECT id FROM transactions WHERE household_id = ? AND id IN ({marks})"
            " AND deleted_at IS NULL", tuple([user["household_id"]] + clean_ids))]
    count = txns.bulk(user["household_id"], clean_ids, action, value or None)
    audit("txn.bulk", request, user, op=action, count=count)
    target = safe_next(next, "/transactions")
    extra = ""
    if action == "delete" and count:
        # Hand back the ids so the banner can offer a real undo.
        keep = ",".join(str(i) for i in undo_ids[:200])
        extra = f"&undo={count}&ids={keep}"
    return redirect(f"{target}{'&' if '?' in target else '?'}bulk={count}{extra}")


@app.post("/transactions/review-all")
def transactions_review_all(request: Request, csrf: str = Form(""), next: str = Form("")):
    """Clear the whole pending-review queue in one tap."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/?error=csrf")
    hid = user["household_id"]
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM transactions WHERE household_id = ?"
        " AND is_pending = 1 AND deleted_at IS NULL", (hid,))
    waiting = int(row["n"] if row else 0)
    if waiting:
        db.execute(
            "UPDATE transactions SET is_pending = 0, updated_at = ?"
            " WHERE household_id = ? AND is_pending = 1 AND deleted_at IS NULL",
            (db.utcnow(), hid))
        audit("transactions.reviewed_all", request, user)
    if next.startswith("/") and not next.startswith("//"):
        return redirect(next)
    return redirect("/")


@app.post("/transactions/{txn_id}/goal")
def txn_goal(request: Request, txn_id: int, csrf: str = Form(""), goal_id: str = Form(""),
             next: str = Form("")):
    """Spend from a save-up goal: the P2 goal_id column, now reachable from the drawer.

    The goal's amount is derived (contributions + earmarks − its linked spending), so this
    writes ONE column and the goal page follows. No balance is edited here.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(next if next.startswith("/") else "/transactions")
    hid = user["household_id"]
    txn = txns.get_transaction(hid, txn_id)
    if txn is None:
        raise HTTPException(status_code=404)
    target = int(goal_id) if goal_id.isdigit() else None
    if target is not None:
        owned = db.query_one("SELECT id FROM goals WHERE household_id = ? AND id = ?", (hid, target))
        if owned is None:
            raise HTTPException(status_code=404)
    db.execute("UPDATE transactions SET goal_id = ? WHERE household_id = ? AND id = ?",
               (target, hid, txn_id))
    audit("txn.goal", request, user, txn=txn_id, goal=target)
    return redirect(next if next.startswith("/") else "/transactions")


@app.post("/transactions/{txn_id}/posted")
def transaction_mark_posted(request: Request, txn_id: int, csrf: str = Form(""),
                            next: str = Form("")):
    """Reviewing a pending charge ends with one tap: it is no longer pending."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/transactions/{txn_id}?error=csrf")
    db.execute(
        "UPDATE transactions SET is_pending = 0, updated_at = ? WHERE id = ? AND household_id = ?",
        (db.utcnow(), txn_id, user["household_id"]))
    if next.startswith("/") and not next.startswith("//"):
        return redirect(next)
    return redirect(f"/transactions/{txn_id}?saved=1")


@app.post("/transactions/{txn_id}/update")
def transaction_update(
    request: Request,
    txn_id: int,
    csrf: str = Form(""),
    merchant: str = Form(""),
    posted_on: str = Form(""),
    amount: str = Form(""),
    category_id: str = Form(""),
    notes: str = Form(""),
    is_pending: str = Form(""),
    excluded: str = Form(""),
    is_transfer: str = Form(""),
    make_rule: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    current = txns.get_transaction(hid, txn_id)
    if current is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        return redirect(f"/transactions/{txn_id}")
    if _pending_edits_blocked(user, current):
        return redirect(f"/transactions/{txn_id}?splits=Pending+charges+are+locked+in+Preferences.")
    has_splits = bool(current["splits"])
    cents = money.parse_money(amount)
    if has_splits and not (amount or "").strip():
        # The amount input is disabled on a split transaction, so it posts empty.
        cents = current["amount_cents"]
    if cents is None or cents == 0 or not merchant.strip():
        return redirect(f"/transactions/{txn_id}?error=fields")
    try:
        day = date.fromisoformat(posted_on).isoformat()
    except ValueError:
        return redirect(f"/transactions/{txn_id}?error=fields")
    if has_splits and cents != current["amount_cents"]:
        # The lines add up to the parent amount; changing the total here would leave the
        # two disagreeing forever. Re-save the split instead.
        return redirect(f"/transactions/{txn_id}?splits=This+transaction+is+split.+"
                        "Change+the+amount+on+the+split+lines+instead.")
    # Only a category this household owns can be filed.
    category = int(category_id) if category_id.isdigit() and txns.category_owned(hid, category_id) else None
    db.execute(
        """UPDATE transactions SET merchant = ?, posted_on = ?, amount_cents = ?, category_id = ?,
               notes = ?, is_pending = ?, excluded = ?, is_transfer = ?, updated_at = ?
           WHERE id = ? AND household_id = ?""",
        (merchant.strip()[:120], day, cents,
         None if has_splits else category,
         notes.strip()[:500] or None, 1 if is_pending else 0, 1 if excluded else 0,
         1 if is_transfer else 0, db.utcnow(), txn_id, hid),
    )
    if not has_splits:
        # Any category from this form is a human decision — including clearing it back to
        # Uncategorized, which must survive the next bank sync.
        db.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ? AND household_id = ?",
                   (txn_id, hid))
        if category is not None:
            db.execute("UPDATE transactions SET is_transfer = ? WHERE id = ? AND household_id = ?",
                       (1 if txns.is_transfer_category(hid, category) else 0, txn_id, hid))
    audit("txn.updated", request, user, txn_id=txn_id)
    if make_rule and category is not None and not has_splits:
        try:
            rule_id, created, swept = rules.learn_merchant_rule(hid, merchant.strip(), category)
        except ValueError:
            return redirect(f"/transactions/{txn_id}?saved=1")
        audit("rule.learned", request, user, rule=rule_id, swept=swept)
        return redirect(f"/transactions/{txn_id}?saved=1&rule={'new' if created else 'updated'}&swept={swept}")
    return redirect(f"/transactions/{txn_id}?saved=1")


@app.post("/transactions/{txn_id}/field")
def transaction_field(
    request: Request,
    txn_id: int,
    csrf: str = Form(""),
    field: str = Form(""),
    value: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    txn = txns.get_transaction(hid, txn_id)
    if txn is None:
        raise HTTPException(status_code=404)
    if not csrf_ok(request, csrf):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
        return redirect(f"/transactions/{txn_id}")
    blocked = _pending_edits_blocked(user, txn)
    if blocked:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": blocked}, status_code=400)
        return redirect(f"/transactions/{txn_id}")

    display: str | None = None
    kind = None
    if field == "merchant":
        value = value.strip()[:120]
        if not value:
            return JSONResponse({"ok": False, "error": "Merchant cannot be empty."}, status_code=400)
        display = value
    elif field == "notes":
        value = value.strip()[:500] or None
        display = value or ""
    elif field == "posted_on":
        try:
            value = date.fromisoformat(value).isoformat()
        except ValueError:
            return JSONResponse({"ok": False, "error": "Use YYYY-MM-DD."}, status_code=400)
        display = _date_label(value)
    elif field == "amount_cents":
        cents = money.parse_money(value)
        if cents is None:
            return JSONResponse({"ok": False, "error": "Not a number."}, status_code=400)
        value = cents
        display = money.format_money(cents)
        kind = "pos" if cents > 0 else "neg"
    elif field == "category_id":
        if value in ("", "none"):
            value = None
            display = "Uncategorized"
        elif value.isdigit():
            cats = {c["id"]: c for c in txns.list_categories(hid)}
            if int(value) not in cats:
                return JSONResponse({"ok": False, "error": "Unknown category."}, status_code=400)
            value = int(value)
            display = cats[value]["name"]
    elif field in ("is_pending", "excluded", "is_transfer"):
        value = 1 if value == "1" else 0
        display = "Yes" if value else "No"
    else:
        return JSONResponse({"ok": False, "error": "Field not editable."}, status_code=400)

    if not txns.update_field(hid, txn_id, field, value):
        message = ("Change the amount on the split lines instead." if field == "amount_cents"
                   and txns.has_splits(txn_id)
                   else "That change is not allowed.")
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": message}, status_code=400)
        return redirect(f"/transactions/{txn_id}?splits={message.replace(' ', '+')}")
    if field == "category_id":
        db.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ? AND household_id = ?",
                   (txn_id, hid))
    txledger.log(hid, txn_id, user["id"], ACTION_FIELDS.get(field, field),
                 str(display) if display is not None else "")
    audit("txn.edited", request, user, txn_id=txn_id, field=field)
    if _wants_json(request):
        return JSONResponse({"ok": True, "display": display, "kind": kind})
    return redirect(f"/transactions/{txn_id}")


@app.get("/transactions/{txn_id}", response_class=HTMLResponse)
def transaction_detail(request: Request, txn_id: int):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    txn = txns.get_transaction(hid, txn_id)
    if txn is None:
        raise HTTPException(status_code=404)
    return render(
        request,
        "transaction_detail.html",
        txn=txn,
        categories=txns.list_categories(hid),
        split_total=sum(s["amount_cents"] for s in txn["splits"]),
    )


@app.post("/transactions/{txn_id}/tags")
def transaction_tags(
    request: Request, txn_id: int, csrf: str = Form(""), tags: str = Form("")
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/transactions/{txn_id}")
    if txns.get_transaction(user["household_id"], txn_id) is None:
        raise HTTPException(status_code=404)
    txns.set_tags(user["household_id"], txn_id, tags.split(","))
    audit("txn.tagged", request, user, txn_id=txn_id)
    return redirect(f"/transactions/{txn_id}")


@app.post("/transactions/{txn_id}/splits")
def transaction_splits(
    request: Request,
    txn_id: int,
    csrf: str = Form(""),
    split_category: list[str] = Form([]),
    split_amount: list[str] = Form([]),
    split_note: list[str] = Form([]),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/transactions/{txn_id}")
    hid = user["household_id"]
    rows = []
    for i, raw in enumerate(split_amount):
        cents = money.parse_money(raw)
        cat = split_category[i] if i < len(split_category) else ""
        note = split_note[i] if i < len(split_note) else ""
        if cents is None and not (cat or note):
            continue  # blank row
        rows.append({"category_id": int(cat) if cat.isdigit() else None,
                     "amount_cents": cents, "note": note})
    try:
        txns.set_splits(hid, txn_id, rows)
    except txns.SplitError as exc:
        return redirect(f"/transactions/{txn_id}?splits={str(exc).replace(' ', '+')}")
    txledger.log(hid, txn_id, user["id"], "split", f"{len(rows)} lines")
    audit("txn.split", request, user, txn_id=txn_id, lines=len(rows))
    return redirect(f"/transactions/{txn_id}?saved=1")


@app.post("/transactions/{txn_id}/splits/clear")
def transaction_splits_clear(
    request: Request, txn_id: int, csrf: str = Form(""), category_id: str = Form("")
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/transactions/{txn_id}")
    txns.clear_splits(user["household_id"], txn_id, int(category_id) if category_id.isdigit() else None)
    txledger.log(user["household_id"], txn_id, user["id"], "unsplit", "Split removed")
    return redirect(f"/transactions/{txn_id}?saved=1")


@app.post("/transactions/{txn_id}/delete")
def transaction_delete(request: Request, txn_id: int, csrf: str = Form(""), next: str = Form("/transactions")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/transactions")
    txns.soft_delete(user["household_id"], txn_id)
    txledger.log(user["household_id"], txn_id, user["id"], "delete", "Deleted")
    audit("txn.deleted", request, user, txn_id=txn_id)
    target = safe_next(next, "/transactions")
    return redirect(f"{target}{'&' if '?' in target else '?'}deleted={txn_id}")


@app.post("/transactions/{txn_id}/restore")
def transaction_restore(request: Request, txn_id: int, csrf: str = Form(""), next: str = Form("/trash")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/trash")
    txns.restore(user["household_id"], txn_id)
    txledger.log(user["household_id"], txn_id, user["id"], "restore", "Restored")
    audit("txn.restored", request, user, txn_id=txn_id)
    return redirect(safe_next(next, "/trash"))

# ---------------------------------------------------------------- P2 ledger actions
def _txn_next(request: Request, next_value: str, txn_id: int | None = None) -> str:
    """Where a drawer action lands. A safe relative URL, else the ledger itself."""
    value = (next_value or "").strip()
    if value.startswith("/") and not value.startswith("//"):
        return value
    return f"/transactions?open={txn_id}" if txn_id else "/transactions"


def _csrf_json(request: Request, csrf: str) -> JSONResponse | None:
    if csrf_ok(request, csrf):
        return None
    return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)


# A field edit's verb in the activity log.
ACTION_FIELDS = {
    "category_id": "category", "merchant": "merchant", "notes": "notes",
    "posted_on": "date", "amount_cents": "amount", "is_pending": "pending",
    "excluded": "hide", "owner_person": "owner", "needs_review_by": "review",
}


def _pending_edits_blocked(user: dict, txn: dict) -> str | None:
    """The Preferences switch that stops a human editing a charge the bank has not settled."""
    if txn.get("is_pending") and not prefs.get(user["id"], "allow_pending_edits"):
        return "Pending charges are locked in Preferences."
    return None


@app.post("/transactions/{txn_id}/review")
def transaction_review(request: Request, txn_id: int, csrf: str = Form(""),
                       value: str = Form("1"), next: str = Form("")):
    """Mark reviewed (or put it back in the queue). One tap, no page state lost."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    txn = txns.get_transaction(hid, txn_id)
    if txn is None:
        raise HTTPException(status_code=404)
    reviewed = value != "0"
    txns.set_reviewed(hid, txn_id, reviewed, user["id"])
    txledger.log(hid, txn_id, user["id"], "review" if reviewed else "unreview",
                 "Reviewed" if reviewed else "Back in the review queue")
    audit("txn.reviewed", request, user, txn_id=txn_id, reviewed=reviewed)
    if _wants_json(request):
        return JSONResponse({"ok": True, "reviewed": reviewed})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/hide")
def transaction_hide(request: Request, txn_id: int, csrf: str = Form(""),
                     value: str = Form("1"), next: str = Form("")):
    """The eye: hide from reports without deleting. Mirrors `excluded` so every total agrees."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    if txns.get_transaction(hid, txn_id) is None:
        raise HTTPException(status_code=404)
    hidden = value != "0"
    txns.set_hidden(hid, txn_id, hidden)
    txledger.log(hid, txn_id, user["id"], "hide" if hidden else "unhide",
                 "Hidden from reports" if hidden else "Back in reports")
    audit("txn.hidden", request, user, txn_id=txn_id, hidden=hidden)
    if _wants_json(request):
        return JSONResponse({"ok": True, "hidden": hidden})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/duplicate")
def transaction_duplicate(request: Request, txn_id: int, csrf: str = Form(""), next: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(_txn_next(request, next, txn_id))
    hid = user["household_id"]
    new_id = txns.duplicate(hid, txn_id)
    if new_id is None:
        raise HTTPException(status_code=404)
    txledger.log(hid, new_id, user["id"], "duplicate", f"Copy of #{txn_id}")
    audit("txn.duplicated", request, user, txn_id=txn_id, copy=new_id)
    return redirect(_txn_next(request, next, new_id))


@app.post("/transactions/{txn_id}/owner")
def transaction_owner(request: Request, txn_id: int, csrf: str = Form(""),
                      value: str = Form("0"), next: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    person = int(value) if value.isdigit() and int(value) in (0, 1, 2) else 0
    txns.update_field(hid, txn_id, "owner_person", person)
    txledger.log(hid, txn_id, user["id"], "owner", txledger.owner_label(hid, person))
    if _wants_json(request):
        return JSONResponse({"ok": True, "display": txledger.owner_label(hid, person)})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/needs-review")
def transaction_needs_review(request: Request, txn_id: int, csrf: str = Form(""),
                             value: str = Form("0"), next: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    person = int(value) if value.isdigit() and int(value) in (0, 1, 2) else 0
    db.execute("UPDATE transactions SET needs_review_by = ?, needs_review = 1, updated_at = ?"
               " WHERE id = ? AND household_id = ?",
               (person, db.utcnow(), txn_id, hid))
    txledger.log(hid, txn_id, user["id"], "review", f"Needs review: {txledger.owner_label(hid, person)}")
    if _wants_json(request):
        return JSONResponse({"ok": True})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/tags/add")
def transaction_tag_add(request: Request, txn_id: int, csrf: str = Form(""),
                        name: str = Form(""), next: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    if txns.get_transaction(hid, txn_id) is None:
        raise HTTPException(status_code=404)
    try:
        tag_id = txledger.add_tag(hid, txn_id, name, user["id"])
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": tag_id, "name": name.strip()})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/tags/remove")
def transaction_tag_remove(request: Request, txn_id: int, csrf: str = Form(""),
                           tag_id: str = Form(""), next: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    hid = user["household_id"]
    if tag_id.isdigit():
        txledger.remove_tag(hid, txn_id, int(tag_id), user["id"])
    if _wants_json(request):
        return JSONResponse({"ok": True})
    return redirect(_txn_next(request, next, txn_id))


@app.post("/transactions/{txn_id}/attachments")
def transaction_attachment(request: Request, txn_id: int, csrf: str = Form(""),
                           file: UploadFile | None = File(None), next: str = Form("")):
    """A receipt image or a PDF, stored under the data dir. Type and size are enforced
    server-side; nothing is ever served inline as HTML or script."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    target = _txn_next(request, next, txn_id)
    if not csrf_ok(request, csrf):
        return redirect(f"{target}{'&' if '?' in target else '?'}upload=csrf")
    if txns.get_transaction(hid, txn_id) is None:
        raise HTTPException(status_code=404)
    if file is None or not file.filename:
        return redirect(f"{target}{'&' if '?' in target else '?'}upload=empty")
    data = file.file.read(txledger.MAX_ATTACHMENT_BYTES + 1)
    try:
        txledger.save_attachment(hid, txn_id, file.filename, file.content_type or "", data, user["id"])
    except txledger.AttachmentError as exc:
        return redirect(f"{target}{'&' if '?' in target else '?'}upload={quote(str(exc))}")
    audit("txn.attachment", request, user, txn_id=txn_id)
    return redirect(f"{target}{'&' if '?' in target else '?'}uploaded=1")


@app.get("/attachments/{attachment_id}")
def attachment_download(request: Request, attachment_id: int):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    row = txledger.attachment(hid, attachment_id)
    if row is None:
        raise HTTPException(status_code=404)
    path = txledger.attachment_file(hid, row)
    if not path.exists():
        raise HTTPException(status_code=404)
    safe_name = re.sub(r'[\r\n";]', "_", row["filename"])
    return Response(
        path.read_bytes(),
        media_type=row["content_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
        },
    )


@app.get("/export/transactions.csv")
def transactions_export(request: Request):
    """The ledger as the Summary panel's filter sees it: a CSV, integer cents turned into
    dollars only at the edge, no HTML and no JSON envelope."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    state = _ledger_state(request, user)
    rows = txns.list_transactions(hid, state["applied"], page=0, per_page=txns.MAX_PER_PAGE,
                                  sort=state["sort"], direction=state["direction"])["rows"]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Date", "Merchant", "Original statement", "Category", "Account", "Notes",
                     "Tags", "Amount", "Pending", "Transfer", "Hidden", "Reviewed", "Owner"])
    for row in rows:
        writer.writerow([
            row["effective_on"], row["merchant_name"] or row["merchant"], row.get("raw_merchant") or "",
            row.get("category_name") or "Uncategorized", row["account_name"], row.get("notes") or "",
            ", ".join(row.get("tags") or []),
            # A CSV is read by machines: a plain decimal with an ASCII minus, not the
            # pretty formatter's Unicode sign.
            f"{int(row['amount_cents']) / 100:.2f}",
            "yes" if row["is_pending"] else "", "yes" if row["is_transfer"] else "",
            "yes" if (row.get("hidden") or row.get("excluded")) else "",
            "yes" if row.get("reviewed_at") else "", txledger.owner_label(hid, row.get("owner_person")),
        ])
    audit("txn.exported", request, user, rows=len(rows))
    filename = f"transactions-{txns.today_iso()}.csv"
    return Response(
        buffer.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "X-Content-Type-Options": "nosniff"},
    )


@app.post("/attachments/{attachment_id}/delete")
def attachment_delete(request: Request, attachment_id: int, csrf: str = Form(""),
                      next: str = Form("/transactions")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(_txn_next(request, next))
    txledger.delete_attachment(user["household_id"], attachment_id)
    audit("txn.attachment_deleted", request, user, attachment=attachment_id)
    return redirect(_txn_next(request, next))


@app.post("/transactions/views")
def transaction_view_save(request: Request, csrf: str = Form(""), name: str = Form(""),
                          query: str = Form(""), next: str = Form("")):
    """Save the current filters + sort + columns under a name (DB, not localStorage)."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/transactions")
    hid = user["household_id"]
    try:
        view_id = txledger.save_view(hid, user["id"], name, query)
    except ValueError as exc:
        return redirect(f"/transactions?view_error={quote(str(exc))}")
    audit("txn.view_saved", request, user, view=view_id)
    target = _txn_next(request, next, None) or "/transactions"
    joiner = "&" if "?" in target else "?"
    return redirect(f"{target}{joiner}view={view_id}&saved_view=1")


@app.post("/transactions/views/{view_id}/rename")
def transaction_view_rename(request: Request, view_id: int, csrf: str = Form(""),
                            name: str = Form(""), next: str = Form("/transactions")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        try:
            txledger.rename_view(user["household_id"], view_id, name)
        except ValueError:
            pass
    return redirect(_txn_next(request, next))


@app.post("/transactions/views/{view_id}/delete")
def transaction_view_delete(request: Request, view_id: int, csrf: str = Form(""),
                            next: str = Form("/transactions")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        txledger.delete_view(user["household_id"], view_id)
    return redirect(_txn_next(request, next))



@app.get("/api/categories")
def api_categories(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse(
        {"ok": True,
         "categories": [{"id": c["id"], "name": c["name"]} for c in txns.list_categories(user["household_id"])]}
    )


@app.get("/trash", response_class=HTMLResponse)
def trash_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(request, "trash.html", rows=txns.list_deleted(user["household_id"]))



# ---------------------------------------------------------------- settings & Plaid
def _setting_get(household_id: int, key: str, default=None):
    row = db.query_one(
        "SELECT value_json FROM settings WHERE household_id = ? AND key = ?", (household_id, key)
    )
    if row is None:
        return default
    try:
        return json.loads(row["value_json"])
    except ValueError:
        return default


def _setting_set(household_id: int, key: str, value) -> None:
    db.execute(
        "INSERT INTO settings(household_id, key, value_json) VALUES (?,?,?)"
        " ON CONFLICT(household_id, key) DO UPDATE SET value_json = excluded.value_json",
        (household_id, key, json.dumps(value)),
    )


def _plaid_items(household_id: int) -> list[dict]:
    rows = db.query_all(
        """SELECT i.*, (SELECT COUNT(*) FROM accounts a
                          WHERE a.plaid_account_id IS NOT NULL
                            AND a.plaid_item_id = i.plaid_item_id) AS account_count,
                         (SELECT COUNT(*) FROM holdings h JOIN accounts a2 ON a2.id = h.account_id
                          WHERE a2.plaid_item_id = i.plaid_item_id AND h.source = 'plaid') AS holdings_count,
                         (SELECT COUNT(*) FROM accounts a3
                          WHERE a3.plaid_item_id = i.plaid_item_id
                            AND a3.type IN ('brokerage','retirement','hsa','other_asset')) AS investment_count
           FROM plaid_items i WHERE i.household_id = ? ORDER BY i.created_at""",
        (household_id,),
    )
    items = [dict(r) for r in rows]
    # Which accounts each connection feeds, by the label every other screen prints. One
    # query for the whole household, then attached — a card that names its accounts is
    # the difference between "a bank is broken" and "this bank, these five balances".
    feeds: dict[str, list[str]] = {}
    for account in networth.list_accounts(household_id, include_archived=True):
        key = account.get("plaid_item_id")
        if key:
            feeds.setdefault(str(key), []).append(networth.account_label(account))
    for item in items:
        names = feeds.get(str(item.get("plaid_item_id")), [])
        item["account_names"] = names
        item["accounts_archived"] = max(0, int(item.get("account_count") or 0) - len(names))
        item["needs_attention"] = item.get("status") != "good"
    return items


@app.get("/setup/connect", response_class=HTMLResponse)
def setup_connect_page(request: Request, saved: int = 0, connected: int = 0, error: str = ""):
    _feature("setup_wizard")
    if not has_users():
        return redirect("/setup")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(
        request,
        "setup_connect.html",
        saved=bool(saved),
        connected=bool(connected),
        error=error,
        plaid_ready=plaid.configured(),
        plaid_env=plaid.env_name(),
        slots_used=_slots_used(user["household_id"]),
        slots_max=plaid.max_items(),
    )


def _slots_used(household_id: int) -> int:
    row = db.query_one("SELECT COUNT(*) AS n FROM plaid_items WHERE household_id = ?", (household_id,))
    return int(row["n"]) if row else 0


def _plaid_cap(value: str, default: int = 10) -> int:
    """Item slots: keep a typo from disabling every Connect button (0)."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if 1 <= number <= 200 else default


def _plaid_env(value: str, default: str = "production") -> str:
    value = (value or "").strip().lower()
    return value if value in {"sandbox", "production"} else default


@app.post("/setup/plaid", response_class=HTMLResponse)
def setup_plaid(
    request: Request,
    csrf: str = Form(""),
    client_id: str = Form(""),
    secret: str = Form(""),
    environment: str = Form("production"),
    max_items: str = Form(""),
    ack: str = Form(""),
):
    _feature("setup_wizard")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    client_id = client_id.strip()
    secret = secret.strip()
    environment = (environment or "production").strip().lower()
    cap = _plaid_cap(max_items)
    stored = settings_store.stored_credentials(hid)
    linked = _slots_used(hid)
    rekeying = (client_id != (stored["client_id"] or "")
                or environment != (stored["env"] or "production"))
    problem = ""
    if not csrf_ok(request, csrf):
        problem = "Session expired. Try again."
    elif not client_id or not secret:
        problem = "Both the client ID and the secret are required."
    elif environment not in {"sandbox", "production"}:
        problem = "Choose production or sandbox."
    elif linked and rekeying:
        # The wizard form is hidden once keys exist, but a stale tab or a direct POST
        # must not silently orphan every stored access token.
        problem = ("You already have linked banks. Change keys in Settings → Plaid credentials, "
                   "where the app warns you that they must be linked again.")
    elif environment == "production" and ack != "1":
        problem = "Tick the real-connections box to continue."
    else:
        ok, message = settings_store.test_credentials(client_id, secret, environment, cap)
        if ok:
            settings_store.save_credentials(hid, client_id, secret, environment, cap)
            _LINK_TOKENS.clear()  # a cached Link token may belong to the old environment
            if environment == "production":
                settings_store.set(hid, "plaid_production_ack", True)
            audit("plaid.credentials", request, user, env=environment)
            return redirect("/setup/connect?saved=1")
        problem = message
    return render(
        request, "setup_connect.html", status_code=400,
        saved=False, error=problem, plaid_ready=plaid.configured(),
        plaid_env=environment, slots_used=_slots_used(hid), slots_max=plaid.max_items(),
        form={"client_id": client_id, "max_items": max_items},
    )


@app.post("/setup/connect/done")
def setup_connect_done(request: Request, csrf: str = Form("")):
    _feature("setup_wizard")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/setup/connect")
    return redirect("/setup/recovery")


@app.get("/setup/recovery", response_class=HTMLResponse)
def setup_recovery_page(request: Request, error: str = ""):
    _feature("setup_wizard")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(request, "setup_recovery.html", error=error,
                  has_key=recovery.has_key(), min_pass=recovery.MIN_PASSPHRASE)


@app.post("/setup/recovery/export")
def setup_recovery_export(
    request: Request,
    csrf: str = Form(""),
    passphrase: str = Form(""),
    confirm: str = Form(""),
):
    _feature("setup_wizard")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/setup/recovery")
    if len(passphrase) < recovery.MIN_PASSPHRASE:
        return redirect(f"/setup/recovery?error=Use+at+least+{recovery.MIN_PASSPHRASE}+characters.")
    if passphrase != confirm:
        return redirect("/setup/recovery?error=The+passphrases+do+not+match.")
    try:
        content = recovery.export(passphrase, user["household_id"])
    except ValueError as exc:
        return redirect(f"/setup/recovery?error={quote(str(exc))}")
    settings_store.set(user["household_id"], "recovery_kit_exported_at", db.utcnow())
    audit("recovery.export", request, user)
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="banana-stand-recovery-kit.txt"',
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/setup/recovery/done")
def setup_recovery_done(request: Request, csrf: str = Form(""), ack: str = Form("")):
    _feature("setup_wizard")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    if not csrf_ok(request, csrf):
        return redirect("/setup/recovery")
    exported = settings_store.get(hid, "recovery_kit_exported_at")
    if not exported and ack != "1":
        return redirect("/setup/recovery?error=Download+a+kit+or+tick+the+skip+box.")
    settings_store.set(hid, "desktop_setup_done", True)
    return redirect("/")


@app.get("/settings/plaid", response_class=HTMLResponse)
def plaid_settings_page(request: Request, saved: int = 0, error: str = ""):
    _feature("bank_keys_screen")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    stored = settings_store.stored_credentials(user["household_id"])
    return render(
        request, "plaid_settings.html", saved=bool(saved), error=error,
        stored=stored, plaid_ready=plaid.configured(), plaid_env=plaid.env_name(),
        slots_used=_slots_used(user["household_id"]), slots_max=plaid.max_items(),
    )


@app.post("/settings/plaid", response_class=HTMLResponse)
def plaid_settings_save(
    request: Request,
    csrf: str = Form(""),
    client_id: str = Form(""),
    secret: str = Form(""),
    environment: str = Form("production"),
    max_items: str = Form(""),
    ack: str = Form(""),
    confirm_rekey: str = Form(""),
):
    _feature("bank_keys_screen")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/plaid?error=Session+expired.+Try+again.")
    hid = user["household_id"]
    stored = settings_store.stored_credentials(hid)
    client_id = client_id.strip() or stored["client_id"]
    secret = secret.strip() or stored["secret"]
    environment = _plaid_env(environment, stored["env"] or "production")
    cap = _plaid_cap(max_items, stored["max_items"] or 10)
    linked = _slots_used(hid)
    keys_changed = (client_id != (stored["client_id"] or "")
                    or environment != (stored["env"] or "production"))
    if linked and keys_changed and confirm_rekey != "1":
        return redirect(
            "/settings/plaid?error=You+have+linked+banks.+Changing+the+client+ID+or+"
            "environment+breaks+them.+Tick+the+re-link+box+to+continue."
        )
    if environment == "production" and ack != "1" and not settings_store.get(
            hid, "plaid_production_ack", False):
        return redirect("/settings/plaid?error=Tick+the+real-connections+box+to+continue.")
    ok, message = settings_store.test_credentials(client_id, secret, environment, cap)
    if not ok:
        return redirect(f"/settings/plaid?error={quote(message)}")
    settings_store.save_credentials(hid, client_id, secret, environment, cap)
    _LINK_TOKENS.clear()  # a cached Link token may belong to the old environment
    if environment == "production":
        settings_store.set(hid, "plaid_production_ack", True)
    audit("plaid.credentials", request, user, env=environment)
    return redirect("/settings/plaid?saved=1")


@app.get("/settings/recovery", response_class=HTMLResponse)
def recovery_page(request: Request, restored: int = 0, error: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(request, "recovery_settings.html", restored=bool(restored), error=error,
                  has_key=recovery.has_key(), min_pass=recovery.MIN_PASSPHRASE)


@app.post("/settings/recovery/export")
def recovery_export(
    request: Request,
    csrf: str = Form(""),
    passphrase: str = Form(""),
    confirm: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/recovery")
    if len(passphrase) < recovery.MIN_PASSPHRASE:
        return redirect(f"/settings/recovery?error=Use+at+least+{recovery.MIN_PASSPHRASE}+characters.")
    if passphrase != confirm:
        return redirect("/settings/recovery?error=The+passphrases+do+not+match.")
    audit("recovery.export", request, user)
    try:
        content = recovery.export(passphrase, user["household_id"])
    except ValueError as exc:
        return redirect(f"/settings/recovery?error={quote(str(exc))}")
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="banana-stand-recovery-kit.txt"',
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/settings/recovery/import")
def recovery_import(
    request: Request,
    csrf: str = Form(""),
    passphrase: str = Form(""),
    kit: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/recovery?error=Session+expired.+Try+again.")
    try:
        recovery.import_kit(kit, passphrase, user["household_id"])
    except (ValueError, OSError) as exc:
        return redirect(f"/settings/recovery?error={quote(str(exc))}")
    _LINK_TOKENS.clear()  # restored credentials may belong to a different environment
    audit("recovery.import", request, user)
    return redirect("/settings/recovery?restored=1")


@app.get("/settings/desktop", response_class=HTMLResponse)
def desktop_settings_page(request: Request, saved: int = 0, check: str = ""):
    _feature("desktop_lan")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    lan = bool(settings_store.get(user["household_id"], "desktop_lan", False))
    port = request.url.port or 8093
    candidates = _lan_candidates()
    primary = candidates[0] if candidates else ""
    return render(request, "desktop_settings.html", lan=lan, saved=bool(saved),
                  lan_url=f"http://{primary}:{port}" if primary else "",
                  alt_urls=[f"http://{ip}:{port}" for ip in candidates[1:4]],
                  has_address=bool(primary),
                  lan_active=os.environ.get("BANANA_LAN_ACTIVE") == "1",
                  check=check, port=port)


@app.get("/settings/desktop/check")
def desktop_settings_check(request: Request):
    """Ask this computer to fetch the address shown on the page.

    Success means the server is bound to the network and the address is right.
    A phone that still cannot connect is then a firewall or Wi-Fi problem, not
    an app problem.
    """
    _feature("desktop_lan")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not settings_store.get(user["household_id"], "desktop_lan", False):
        return redirect("/settings/desktop?check=off")
    port = request.url.port or 8093
    ip = _lan_ip()
    if not ip:
        return redirect("/settings/desktop?check=noip")
    url = f"http://{ip}:{port}/healthz"
    try:
        ok = httpx.get(url, timeout=2.5).status_code == 200
    except httpx.HTTPError:
        ok = False
    return redirect("/settings/desktop?check=" + ("ok" if ok else "fail"))


@app.post("/settings/desktop")
def desktop_settings_save(
    request: Request, csrf: str = Form(""), lan: str = Form(""), next: str = Form("")
):
    _feature("desktop_lan")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/desktop")
    settings_store.set(user["household_id"], "desktop_lan", lan == "1")
    audit("desktop.lan", request, user, enabled=lan == "1")
    if next == "settings":
        return redirect("/settings?tab=phone&saved=phone")
    return redirect("/settings/desktop?saved=1")


def _private_v4(ip: str) -> bool:
    try:
        first, second = (int(part) for part in ip.split(".")[:2])
    except (ValueError, IndexError):
        return False
    if first == 10:
        return True
    if first == 192 and second == 168:
        return True
    return first == 172 and 16 <= second <= 31


def _lan_candidates() -> list[str]:
    """Private IPv4 addresses, best first.

    The address the OS would use for an outside route is normally the Wi-Fi or
    Ethernet adapter the phone shares. getaddrinfo can list Hyper-V, WSL, or
    VirtualBox adapters first, so they go after it rather than ahead of it.
    """
    found: list[str] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))  # TEST-NET; no packet is sent
        route_ip = sock.getsockname()[0]
    except OSError:
        route_ip = ""
    finally:
        sock.close()
    if _private_v4(route_ip):
        found.append(route_ip)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _private_v4(ip) and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def _lan_ip() -> str:
    candidates = _lan_candidates()
    return candidates[0] if candidates else ""


SETTINGS_TABS = ("profile", "display", "dashboard", "notifications", "security", "household", "members",
                 "preferences", "institutions", "categories", "merchants", "rules", "tags",
                 "data", "bank", "phone", "updates", "manage", "about")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, linked: int = 0, error: str = "", tab: str = "profile"):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    items = _plaid_items(hid)
    if linked and not settings_store.get(hid, "desktop_setup_done", False):
        # The wizard's Connect button lands here; bring the user back to the wizard.
        return redirect("/setup/connect?connected=1")
    hint_row = db.query_one("SELECT password_hint FROM users WHERE id = ?", (user["id"],))
    if tab not in SETTINGS_TABS:
        tab = "profile"
    if not request.query_params.get("tab") and (linked or error or request.query_params.get("reconnected")):
        # Coming back from Plaid: land on the section that has the answer.
        tab = "bank"
    # The routed pages (/settings/<section>) and the old tabs render the same template;
    # `section` is the new name, `tab` stays for the existing forms and fallbacks.
    section = nav.SETTINGS_ALIASES.get(tab, tab)
    if section not in SETTINGS_SECTION_KEYS:
        section = "profile"
    lan = config.features()["desktop_lan"] and bool(settings_store.get(hid, "desktop_lan", False))
    port = request.url.port or 8093
    candidates = _lan_candidates() if config.features()["desktop_lan"] else []
    primary = candidates[0] if candidates else ""
    installable = (config.features()["updater"] and os.name == "nt"
                   and bool(getattr(sys, "frozen", False)))
    extra: dict[str, Any] = {}
    if section == "dashboard":
        extra["dashboard_cards"] = dashboard.cards_for(config.EDITION)
        extra["dashboard_layout"] = dashboard.load_layout(user["id"], config.EDITION)
        extra["layout_hidden"] = {r["key"] for r in extra["dashboard_layout"] if r["hidden"]}
    elif section == "categories":
        # A household that has never opened the ledger still gets the seed taxonomy here;
        # the settings page is the one place that must describe the whole category set.
        categories.ensure_taxonomy(hid)
        extra["category_groups"] = categories.by_group(hid, include_archived=True)
    elif section == "tags":
        extra["tag_rows"] = txledger.tag_rows(hid)
    elif section == "merchants":
        extra["merchant_rows"] = txledger.merchant_rows(hid)
        extra["merchant_count"] = txledger.merchant_count(hid)
        extra["duplicates"] = txledger.possible_duplicates(hid)
        extra["shorten"] = txledger.shorten
        extra["merge_log"] = txledger.merge_log(hid)
    elif section == "rules":
        extra["rule_list"] = rules.list_rules(hid)
        extra["cats"] = txledger.category_groups(hid)
        extra["flat_cats"] = txns.list_categories(hid)
        extra["rule_accounts"] = networth.list_accounts(hid)
        extra["rule_ops"] = rules.OPS
        extra["rule_fields"] = rules.FIELD_LABELS
        extra["rule_field_ops"] = rules.FIELD_OPS
        extra["rule_actions"] = rules.ACTION_LABELS
        extra["rule_members"] = txledger.member_rows(hid)

    elif section == "members":
        extra["members"] = db.query_all(
            "SELECT id, display_name, email, created_at FROM users WHERE household_id = ? ORDER BY id",
            (hid,))
    elif section == "notifications":
        extra["alert_settings"] = {key: alerts.get_setting(hid, key) for key in alerts.DEFAULT_SETTINGS}
        extra["notify_prefs"] = notify.get(hid)
    elif section == "data":
        extra["export_month"] = budgets.month_key(db.local_today())
        extra["database_bytes"] = db.db_size_bytes()
    return render(
        request,
        "settings.html",
        **extra,
        tab=tab,
        section=section,
        settings_key=section,
        lan=lan,
        port=port,
        lan_url=f"http://{primary}:{port}" if primary else "",
        alt_urls=[f"http://{ip}:{port}" for ip in candidates[1:4]],
        lan_active=os.environ.get("BANANA_LAN_ACTIVE") == "1",
        installer=updates.install_target(hid) if installable else None,
        packaged=bool(getattr(sys, "frozen", False)),
        items=items,
        plaid_ready=plaid.configured(),
        plaid_env=plaid.env_name(),
        plaid_max=plaid.max_items(),
        slots_used=len(items),
        production_ack=bool(_setting_get(hid, "plaid_production_ack", False)),
        linked=bool(linked),
        error=error,
        accounts=networth.list_accounts(hid),
        backups=maintenance.backup_status(),
        household=db.query_one("SELECT name, buffer_cents FROM households WHERE id = ?", (hid,)),
        saved=request.query_params.get("saved"),
        hint=(hint_row["password_hint"] if hint_row else "") or "",
        pwerr=request.query_params.get("pwerr", ""),
        update_check=config.features()["updater"] and updates.enabled(hid),
        update_notice=updates.notice(hid) if config.features()["updater"] else None,
        checked=request.query_params.get("checked", ""),
    )


def _as_int(value, default=None):
    """An int from a form/DB string, or `default`. Never raises on a stray value."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _wants_json(request: Request) -> bool:
    """Settings forms post with fetch: reply with a status instead of a redirect."""
    return request.headers.get("x-requested-with") == "fetch"


_SECTION_TABS = {
    "dashboard": "dashboard",
    "profile": "profile",
    "household": "household",
    "password": "security",
    "hint": "security",
    "updates": "updates",
    "display": "display",
    "preferences": "preferences",
    "notifications": "notifications",
}


def _saved(request: Request, section: str, message: str = "Saved."):
    if _wants_json(request):
        return JSONResponse({"ok": True, "message": message})
    tab = _SECTION_TABS.get(section, "profile")
    return redirect(f"/settings?tab={tab}&saved={section}")


def _save_error(request: Request, message: str, tab: str = "security"):
    if _wants_json(request):
        return JSONResponse({"ok": False, "error": message}, status_code=400)
    return redirect(f"/settings?tab={tab}&pwerr=" + quote(message))


@app.post("/settings/profile")
def settings_profile(
    request: Request,
    csrf: str = Form(""),
    display_name: str = Form(""),
    username: str = Form(""),
    household: str = Form(""),
    buffer: str = Form("0"),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.", tab="profile")

    display_name = " ".join(display_name.split())[:40]
    if not security.valid_name(display_name):
        return _save_error(
            request,
            "Your name needs 2-40 characters: letters, digits, spaces, dots, dashes or apostrophes.",
            tab="profile",
        )
    handle = security.normalize_login(username)
    if not security.valid_login(handle):
        return _save_error(
            request,
            "That username needs 2-40 letters, digits, dots, dashes or underscores, or an email address.",
            tab="profile",
        )
    taken = db.query_one(
        "SELECT id FROM users WHERE email = ? AND id <> ?", (handle, user["id"])
    )
    if taken is not None:
        return _save_error(request, "That username is already taken.", tab="profile")

    name = " ".join((household or "").split())[:80] or config.APP_NAME
    try:
        cents = int(round(float(buffer or 0) * 100))
    except ValueError:
        return _save_error(request, "That buffer is not a number.", tab="profile")
    if cents < 0:
        return _save_error(request, "The buffer cannot be negative.", tab="profile")

    with db.session_scope() as conn:
        conn.execute(
            "UPDATE users SET display_name = ?, email = ? WHERE id = ?",
            (display_name, handle, user["id"]),
        )
        conn.execute(
            "UPDATE households SET name = ?, buffer_cents = ? WHERE id = ?",
            (name, cents, user["household_id"]),
        )
    audit("user.profile_changed", request, user, username=handle)

    message = "Profile saved."
    if _wants_json(request):
        response = JSONResponse({"ok": True, "message": message})
    else:
        response = redirect("/settings?tab=profile&saved=profile")
    # The remembered name on the sign-in page is the old handle now.
    response.delete_cookie("bs_last_user", path="/")
    return response


@app.post("/settings/install")
def settings_install(request: Request, csrf: str = Form("")):
    _feature("updater")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.", tab="updates")
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return _save_error(request, "Installing from inside the app works in the Windows build only.", tab="updates")
    target = updates.install_target(user["household_id"])
    if target is None:
        return _save_error(request, "No newer version is ready to download. Press Check now first.", tab="updates")
    audit("settings.update_install", request, user, version=target["version"])
    updates.install_async(target)
    return _saved(
        request,
        "updates",
        f"Downloading {target['version']}… The app will close and reopen when the installer finishes.",
    )


@app.post("/settings/password")
def settings_password(
    request: Request,
    csrf: str = Form(""),
    current: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.")
    row = db.query_one("SELECT password_hash FROM users WHERE id = ?", (user["id"],))
    if row is None or not security.verify_password(row["password_hash"], current):
        return _save_error(request, "Current password is incorrect.")
    if password != password2:
        return _save_error(request, "The two new passwords don't match.")
    problem = security.password_problem(password)
    if problem:
        return _save_error(request, problem)
    db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
               (security.hash_password(password), user["id"]))
    # Keep the browser that made the change; drop every other session.
    db.execute("DELETE FROM sessions WHERE user_id = ? AND id != ?", (user["id"], user["session_id"]))
    audit("user.password_changed", request, user)
    return _saved(request, "password", "Password changed. Other signed-in devices were signed out.")


@app.post("/settings/hint")
def settings_hint(request: Request, csrf: str = Form(""), hint: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.")
    problem = security.hint_problem(hint)
    if problem:
        return _save_error(request, problem)
    db.execute("UPDATE users SET password_hint = ? WHERE id = ?",
               (security.clean_hint(hint) or None, user["id"]))
    audit("user.hint_changed", request, user)
    return _saved(request, "hint", "Hint saved.")


@app.post("/settings/updates")
def settings_updates(
    request: Request,
    csrf: str = Form(""),
    check: str = Form(""),
    force: str = Form(""),
):
    _feature("updater")
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.")
    hid = user["household_id"]
    on = bool(check)
    updates.set_enabled(hid, on)
    audit("settings.update_check", request, user, enabled=on, force=bool(force))
    if force and on:
        # "Check now" is an explicit click: wait for the answer instead of
        # spinning a background thread and saying nothing.
        result = updates.check_now(hid)
        audit("settings.update_checked", request, user, status=result["status"])
        if _wants_json(request):
            if result["status"] == "error":
                return JSONResponse({"ok": False, "error": result["message"]}, status_code=400)
            return JSONResponse({"ok": True, "message": result["message"]})
        return redirect("/settings?checked=" + result["status"])
    if on:
        updates.refresh_async(hid)
    return _saved(request, "updates", "Saved.")


@app.post("/settings/plaid/ack")
def settings_plaid_ack(request: Request, csrf: str = Form(""), ack: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    _setting_set(user["household_id"], "plaid_production_ack", bool(ack))
    audit("plaid.ack", request, user, ack=bool(ack))
    return redirect("/settings")


# link token cache: key -> (token, expiry epoch). Cleared per process; 10 minutes is
# well inside Plaid's 30-minute token life.
_LINK_TOKENS: dict[str, tuple[str, float]] = {}


@app.post("/plaid/link-token")
def plaid_link_token(request: Request, csrf: str = Form(""), mode: str = Form("new"), item_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False, "error": "Signed out."}, status_code=401)
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    if not plaid.configured():
        return JSONResponse({"ok": False, "error": "Plaid is not configured."}, status_code=400)

    hid = user["household_id"]
    if mode in ("update", "consent"):
        row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                           (int(item_id) if item_id.isdigit() else 0, hid))
        if row is None:
            return JSONResponse({"ok": False, "error": "Unknown connection."}, status_code=404)
    else:
        if plaid.env_name() == "production" and not _setting_get(hid, "plaid_production_ack", False):
            return JSONResponse({"ok": False, "error": "Confirm the production warning in Settings first."}, status_code=400)
        if len(_plaid_items(hid)) >= plaid.max_items():
            return JSONResponse({"ok": False, "error": "No Plaid Item slots left."}, status_code=400)

    # Plaid rate-limits repeated Link attempts, and a handed-out token stays valid for
    # 30 minutes, so reuse one for ten minutes instead of minting a fresh token per click.
    key = f"{hid}:{mode}:{item_id if mode in ('update', 'consent') else ''}"
    now = time.time()
    cached = _LINK_TOKENS.get(key)
    if cached and cached[1] > now:
        return JSONResponse({"ok": True, "link_token": cached[0], "env": plaid.env_name(), "cached": True})

    try:
        if mode in ("update", "consent"):
            token = plaid.decrypt_token(row["access_token_enc"])
            # Consent mode opens update mode purely to collect permission for a product
            # the Item was not linked with (investments), so Holdings can be pulled.
            extra = ["investments"] if mode == "consent" else None
            link_token = plaid.create_link_token(user["id"], access_token=token,
                                                 additional_products=extra)
        else:
            link_token = plaid.create_link_token(user["id"])
    except plaid.PlaidError as exc:
        audit("plaid.link_token_failed", request, user, code=exc.code)
        if exc.code in ("RATE_LIMIT", "RATE_LIMIT_EXCEEDED", "LINK_ATTEMPT_LIMIT"):
            return JSONResponse({
                "ok": False, "rate_limited": True, "retry_after": 600,
                "error": "Plaid is rate-limiting new Link attempts on this connection. "
                         "Wait a few minutes, then try once.",
            }, status_code=429)
        return JSONResponse({"ok": False, "error": exc.message or "Plaid rejected the request."},
                            status_code=502)

    _LINK_TOKENS[key] = (link_token, now + 600)
    return JSONResponse({"ok": True, "link_token": link_token, "env": plaid.env_name()})


def _refresh_plaid_item(household_id: int, item_id: int) -> str | None:
    """A connection just signed in again: mark it good, then pull transactions and holdings."""
    db.execute("UPDATE plaid_items SET status = 'good', error_code = NULL, updated_at = ? WHERE id = ?",
               (db.utcnow(), item_id))
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                       (item_id, household_id))
    if row is None:
        return "missing"
    fresh = dict(row)
    summary = plaid_sync.sync_item(household_id, fresh)
    has_investments = db.query_one(
        "SELECT id FROM accounts WHERE plaid_item_id = ? AND type IN"
        " ('brokerage','retirement','crypto','investment') LIMIT 1",
        (fresh["plaid_item_id"],),
    )
    if has_investments:
        plaid_sync.sync_holdings(household_id, fresh)
    return summary.get("error")


@app.post("/plaid/reconnected")
def plaid_reconnected(request: Request, csrf: str = Form(""), item_id: str = Form("")):
    """Update mode finished without a public token (the common case): refresh in place."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    item_id_int = int(item_id) if item_id.isdigit() else 0
    if db.query_one("SELECT id FROM plaid_items WHERE id = ? AND household_id = ?",
                    (item_id_int, user["household_id"])) is None:
        raise HTTPException(status_code=404)
    error = _refresh_plaid_item(user["household_id"], item_id_int)
    audit("plaid.reconnected", request, user, item=item_id_int)
    if error:
        return redirect(f"/settings?error={error}")
    return redirect("/settings?reconnected=1")


@app.post("/plaid/exchange")
def plaid_exchange(
    request: Request,
    csrf: str = Form(""),
    public_token: str = Form(""),
    institution_id: str = Form(""),
    institution_name: str = Form(""),
    item_id: str = Form(""),
    mode: str = Form(""),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf) or not public_token:
        return redirect("/settings?error=csrf")
    hid = user["household_id"]
    try:
        exchanged = plaid.exchange_public_token(public_token)
    except plaid.PlaidError as exc:
        audit("plaid.exchange_failed", request, user, code=exc.code)
        return redirect(f"/settings?error={exc.code}")

    plaid_item_id = exchanged.get("item_id", "")
    access_token = exchanged["access_token"]
    # Update mode ends with the *same* Item (sometimes a re-initialized one), so the
    # public token belongs to a connection we already hold — refresh it instead of
    # refusing it as a duplicate.
    target = None
    if item_id.isdigit():
        target = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                              (int(item_id), hid))
    if target is not None:
        now = db.utcnow()
        new_plaid_id = plaid_item_id or target["plaid_item_id"]
        db.execute(
            """UPDATE plaid_items SET plaid_item_id = ?, access_token_enc = ?, status = 'good',
                   error_code = NULL, updated_at = ? WHERE id = ?""",
            (new_plaid_id, plaid.encrypt_token(access_token), now, target["id"]),
        )
        if new_plaid_id != target["plaid_item_id"]:
            # A re-initialized Item gets a new id; keep the accounts pointed at it.
            db.execute("UPDATE accounts SET plaid_item_id = ? WHERE plaid_item_id = ? AND household_id = ?",
                       (new_plaid_id, target["plaid_item_id"], hid))
        audit("plaid.reconnected", request, user, item=target["id"])
        error = _refresh_plaid_item(hid, target["id"])
        if error:
            return redirect(f"/settings?error={error}")
        return redirect("/settings?reconnected=1")

    if db.query_one("SELECT id FROM plaid_items WHERE plaid_item_id = ?", (plaid_item_id,)):
        # Link already counted this Item against the Trial cap. We cannot get the slot
        # back, but do not leave a live token with no row pointing at it.
        try:
            plaid.item_remove(access_token)
        except plaid.PlaidError:
            pass
        return redirect("/settings?error=already_linked")

    name = institution_name
    inst_id = institution_id
    try:
        info = plaid.item_get(access_token).get("item", {})
        inst_id = inst_id or info.get("institution_id", "")
        if inst_id:
            name = name or plaid.institutions_get_by_id(inst_id).get("name", "")
    except plaid.PlaidError:
        pass

    now = db.utcnow()
    item_pk = db.execute(
        """INSERT INTO plaid_items(household_id, plaid_item_id, access_token_enc, institution_id,
               institution_name, status, created_at, updated_at)
           VALUES (?,?,?,?,?,'good',?,?)""",
        (hid, plaid_item_id, plaid.encrypt_token(access_token), inst_id, name or "Linked institution", now, now),
    )
    audit("plaid.linked", request, user, item=item_pk, institution=name or inst_id)
    return redirect(f"/plaid/review?item={item_pk}")


@app.get("/plaid/review", response_class=HTMLResponse)
def plaid_review(request: Request, item: int = 0, error: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?", (item, hid))
    if row is None:
        raise HTTPException(status_code=404)
    try:
        accounts = plaid.accounts_get(plaid.decrypt_token(row["access_token_enc"]))
    except plaid.PlaidError as exc:
        return redirect(f"/settings?error={exc.code}")
    for acct in accounts:
        acct["suggested_type"] = plaid_sync.local_type(acct)
    all_accounts = networth.list_accounts(hid, include_archived=True)
    existing = [a for a in all_accounts if not a["plaid_account_id"]]
    known = {a["plaid_account_id"] for a in all_accounts if a["plaid_account_id"]}
    return render(
        request, "plaid_review.html",
        item=dict(row), accounts=accounts, existing=existing, error=error,
        institution=row["institution_name"], known=known,
    )


@app.post("/plaid/review")
async def plaid_review_save(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/settings?error=csrf")
    hid = user["household_id"]
    item = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                        (int(form.get("item") or 0), hid))
    if item is None:
        raise HTTPException(status_code=404)
    try:
        remote = plaid.accounts_get(plaid.decrypt_token(item["access_token_enc"]))
    except plaid.PlaidError as exc:
        return redirect(f"/settings?error={exc.code}")

    by_id = {a["account_id"]: a for a in remote}
    for acct in remote:
        acct["_institution"] = item["institution_name"]
        acct["item_id"] = item["plaid_item_id"]
    choices = []
    for plaid_id in form.getlist("plaid_account_id"):
        raw = str(form.get(f"mode_{plaid_id}") or "new")
        mode, account_id = "new", None
        if raw == "skip":
            mode = "skip"
        elif raw.startswith("existing:"):
            mode, account_id = "existing", raw.split(":", 1)[1]
        choices.append({
            "plaid_account_id": plaid_id,
            "mode": mode,
            "account_id": account_id,
            "plaid_account": by_id.get(plaid_id),
        })
    result = plaid_sync.import_accounts(hid, item["id"], choices)
    summary = plaid_sync.sync_item(hid, dict(item))
    # Both dicts carry a "skipped" key (accounts vs transactions); namespace one side.
    meta = {f"accounts_{k}": v for k, v in result.items()}
    meta.update(summary)
    audit("plaid.synced", request, user, item=item["id"], **meta)
    if summary.get("error"):
        return redirect(f"/settings?error={summary['error']}")
    return redirect("/settings?linked=1")


@app.post("/plaid/sync/{item_id}")
def plaid_sync_now(request: Request, item_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                       (item_id, user["household_id"]))
    if row is None:
        raise HTTPException(status_code=404)
    summary = plaid_sync.sync_item(user["household_id"], dict(row))
    audit("plaid.sync_manual", request, user, item=item_id, **summary)
    return redirect(f"/settings?error={summary['error']}" if summary.get("error") else "/settings")


@app.post("/plaid/consented")
def plaid_consented(request: Request, csrf: str = Form(""), item_id: str = Form("")):
    """Link finished collecting investments consent: pull holdings straight away."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                       (int(item_id) if item_id.isdigit() else 0, user["household_id"]))
    if row is None:
        raise HTTPException(status_code=404)
    summary = plaid_sync.sync_holdings(user["household_id"], dict(row))
    audit("plaid.holdings_synced", request, user, item=row["id"], **summary)
    if summary["error"]:
        return redirect(f"/settings?error={summary['error']}")
    return redirect("/portfolio?synced=1")


@app.post("/plaid/sync-holdings/{item_id}")
def plaid_sync_holdings(request: Request, item_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?",
                       (item_id, user["household_id"]))
    if row is None:
        raise HTTPException(status_code=404)
    summary = plaid_sync.sync_holdings(user["household_id"], dict(row))
    audit("plaid.holdings_synced", request, user, item=item_id, **summary)
    if summary["error"]:
        return redirect(f"/settings?error={summary['error']}")
    return redirect("/portfolio?synced=1")


@app.post("/plaid/remove/{item_id}")
def plaid_remove(request: Request, item_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings?error=csrf")
    hid = user["household_id"]
    row = db.query_one("SELECT * FROM plaid_items WHERE id = ? AND household_id = ?", (item_id, hid))
    if row is None:
        raise HTTPException(status_code=404)
    try:
        plaid.item_remove(plaid.decrypt_token(row["access_token_enc"]))
    except plaid.PlaidError as exc:
        # A failed revoke must not destroy the only copy of the access token: without
        # it the Item lives on at Plaid and can never be cleaned up. Keep the row so
        # the user can retry. "Not found" means it is already gone.
        if exc.code not in {"ITEM_NOT_FOUND", "INVALID_ACCESS_TOKEN", "INVALID_ITEM_ID"}:
            message = f"Could not unlink this bank at Plaid ({exc.code}). The connection was kept so you can try again."
            return redirect(f"/settings?error={quote(message)}")
    db.execute("UPDATE accounts SET plaid_item_id = NULL WHERE household_id = ? AND plaid_item_id = ?",
               (hid, row["plaid_item_id"]))
    db.execute("UPDATE transactions SET plaid_item_id = NULL WHERE household_id = ? AND plaid_item_id = ?",
               (hid, item_id))
    db.execute("DELETE FROM plaid_items WHERE id = ?", (item_id,))
    audit("plaid.removed", request, user, item=item_id)
    return redirect("/settings")


@app.post("/webhooks/plaid")
async def plaid_webhook(request: Request):
    raw = await request.body()
    if not plaid.configured():
        return JSONResponse({"ok": False}, status_code=404)
    token = request.headers.get("plaid-verification", "")
    if not token:
        return JSONResponse({"ok": False}, status_code=401)
    try:
        plaid.verify_webhook(token, raw)
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False}, status_code=401)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"ok": False}, status_code=400)
    item_id = payload.get("item_id")
    if item_id:
        row = db.query_one("SELECT * FROM plaid_items WHERE plaid_item_id = ?", (item_id,))
        if row is not None:
            plaid_sync.sync_item(row["household_id"], dict(row))
    return JSONResponse({"ok": True})



# ---------------------------------------------------------------- categories
@app.get("/categories", response_class=HTMLResponse)
def categories_page(request: Request, archived: int = 0):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    return render(
        request, "categories.html",
        tree=categories.tree(hid),
        flat=categories.list_categories(hid, include_archived=bool(archived)),
        groups=categories.by_group(hid, include_archived=bool(archived)),
        archived_view=bool(archived),
    )


@app.post("/categories")
def category_create(request: Request, csrf: str = Form(""), name: str = Form(""),
                    kind: str = Form("expense"), parent_id: str = Form(""), color: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/categories?error=csrf")
    try:
        categories.create(user["household_id"], name, kind,
                          int(parent_id) if parent_id.isdigit() else None, color or None)
    except ValueError as exc:
        return redirect(f"/categories?error={str(exc).replace(' ', '+')}")
    return redirect("/categories")


@app.get("/categories/{category_id}", response_class=HTMLResponse)
def category_detail(request: Request, category_id: int):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    cat = categories.get_category(hid, category_id)
    if cat is None:
        raise HTTPException(status_code=404)
    others = [c for c in categories.list_categories(hid) if c["id"] != category_id]
    return render(request, "category_detail.html", cat=cat, others=others,
                  parents=[c for c in others if not c["parent_id"]])


@app.post("/categories/{category_id}/update")
def category_update(request: Request, category_id: int, csrf: str = Form(""),
                    name: str = Form(""), kind: str = Form(""), parent_id: str = Form(""),
                    color: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/categories/{category_id}")
    try:
        categories.update(user["household_id"], category_id, name=name or None, kind=kind or None,
                          parent_id=int(parent_id) if parent_id.isdigit() else None, color=color or None)
    except ValueError as exc:
        return redirect(f"/categories/{category_id}?error={str(exc).replace(' ', '+')}")
    return redirect("/categories")


@app.post("/categories/{category_id}/merge")
def category_merge(request: Request, category_id: int, csrf: str = Form(""), target_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/categories/{category_id}")
    try:
        moved = categories.merge(user["household_id"], category_id, int(target_id or 0))
    except ValueError as exc:
        return redirect(f"/categories/{category_id}?error={str(exc).replace(' ', '+')}")
    audit("category.merged", request, user, source=category_id, target=target_id, moved=moved)
    return redirect("/categories?merged=1")


@app.post("/categories/{category_id}/archive")
def category_archive(request: Request, category_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        try:
            categories.archive(user["household_id"], category_id)
        except ValueError:
            pass
    return redirect("/categories")


@app.post("/categories/{category_id}/restore")
def category_restore(request: Request, category_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        categories.restore(user["household_id"], category_id)
    return redirect("/categories?archived=1")


# ---------------------------------------------------------------- rules
def _rule_conditions(field0="", op0="", value0="", field1="", op1="", value1="",
                     field2="", op2="", value2="") -> list[dict]:
    return rules.parse_conditions([
        {"field": field0, "op": op0, "value": value0},
        {"field": field1, "op": op1, "value": value1},
        {"field": field2, "op": op2, "value": value2},
    ])


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    return render(
        request, "rules.html",
        rule_list=rules.list_rules(hid),
        aliases=rules.list_aliases(hid),
        cats=categories.list_categories(hid),
    )


@app.get("/rules/new", response_class=HTMLResponse)
def rule_new_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    return render(request, "rule_form.html", rule=None, cats=categories.list_categories(hid),
                  accounts=networth.list_accounts(hid), ops=rules.OPS, fields=rules.FIELD_LABELS)


@app.post("/rules/new")
def rule_create(request: Request, csrf: str = Form(""), name: str = Form(""),
                action_type: str = Form("category"), action_value: str = Form(""),
                apply_to: str = Form("uncategorized"),
                field0: str = Form(""), op0: str = Form(""), value0: str = Form(""),
                field1: str = Form(""), op1: str = Form(""), value1: str = Form(""),
                field2: str = Form(""), op2: str = Form(""), value2: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/rules/new?error=csrf")
    try:
        conditions = _rule_conditions(field0, op0, value0, field1, op1, value1, field2, op2, value2)
        if not name.strip():
            raise ValueError("Give the rule a name.")
        if action_type not in ("category", "tag", "transfer", "exclude"):
            raise ValueError("Pick an action.")
        rid = rules.create_rule(user["household_id"], name, conditions, action_type,
                                action_value.strip() or None, apply_to)
    except ValueError as exc:
        return redirect(f"/rules/new?error={str(exc).replace(' ', '+')}")
    audit("rule.created", request, user, rule=rid)
    return redirect(f"/rules/{rid}")


@app.get("/rules/{rule_id}", response_class=HTMLResponse)
def rule_detail(request: Request, rule_id: int, preview: int = 0, applied: int = 0):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    rule = rules.get_rule(hid, rule_id)
    if rule is None:
        raise HTTPException(status_code=404)
    preview_data = rules.preview(hid, rule["conditions"], rule["apply_to"]) if preview else None
    return render(request, "rule_form.html", rule=rule, cats=categories.list_categories(hid),
                  accounts=networth.list_accounts(hid), ops=rules.OPS, fields=rules.FIELD_LABELS,
                  preview_data=preview_data, applied=applied or None,
                  summary=rules.rule_summary(rule))


@app.post("/rules/{rule_id}/update")
def rule_update(request: Request, rule_id: int, csrf: str = Form(""), name: str = Form(""),
                action_type: str = Form("category"), action_value: str = Form(""),
                apply_to: str = Form("uncategorized"),
                field0: str = Form(""), op0: str = Form(""), value0: str = Form(""),
                field1: str = Form(""), op1: str = Form(""), value1: str = Form(""),
                field2: str = Form(""), op2: str = Form(""), value2: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/rules/{rule_id}")
    try:
        conditions = _rule_conditions(field0, op0, value0, field1, op1, value1, field2, op2, value2)
        rules.update_rule(
            user["household_id"], rule_id,
            name=name.strip()[:80], conditions_json=json.dumps(conditions),
            action_type=action_type, action_value=action_value.strip() or None, apply_to=apply_to,
        )
    except ValueError as exc:
        return redirect(f"/rules/{rule_id}?error={str(exc).replace(' ', '+')}")
    return redirect(f"/rules/{rule_id}")


@app.post("/rules/{rule_id}/toggle")
def rule_toggle(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        rule = rules.get_rule(user["household_id"], rule_id)
        if rule:
            rules.update_rule(user["household_id"], rule_id, enabled=0 if rule["enabled"] else 1)
    return redirect("/rules")


@app.post("/rules/{rule_id}/delete")
def rule_delete(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        rules.delete_rule(user["household_id"], rule_id)
    return redirect("/rules")


@app.post("/rules/{rule_id}/apply")
def rule_apply(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/rules/{rule_id}")
    count = rules.run_history(user["household_id"], rule_id)
    audit("rule.applied", request, user, rule=rule_id, count=count)
    return redirect(f"/rules/{rule_id}?applied={count}")

# ---------------------------------------------------------------- P2 settings: rules, merchants, tags
def _rule_conditions_list(fields: list[str], ops: list[str], values: list[str]) -> list[dict]:
    rows = []
    for index, field in enumerate(fields):
        value = values[index] if index < len(values) else ""
        op = ops[index] if index < len(ops) else ""
        if (field or "").strip() and (value or "").strip():
            rows.append({"field": field, "op": op, "value": value})
    return rules.parse_conditions(rows)


def _rule_actions_list(kinds: list[str], values: list[str], texts: list[str] | None = None,
                       persons: list[str] | None = None) -> list[dict]:
    """Three controls per action row; the type picks which one is the value.

    A category is an id, a tag or a merchant is text, an owner is a person index — the
    builder renders all three and shows the one the type needs.
    """
    texts = texts or []
    persons = persons or []
    rows = []
    for index, kind in enumerate(kinds):
        kind = (kind or "").strip()
        if not kind:
            continue
        if kind in ("tag", "merchant"):
            value = texts[index] if index < len(texts) else ""
        elif kind == "owner":
            value = persons[index] if index < len(persons) else "0"
        else:
            value = values[index] if index < len(values) else ""
        rows.append({"type": kind, "value": value})
    return rules.parse_actions(rows)


@app.post("/settings/rules/create")
def rule_builder_create(
    request: Request,
    csrf: str = Form(""),
    name: str = Form(""),
    apply_to: str = Form("uncategorized"),
    cond_field: list[str] = Form([]),
    cond_op: list[str] = Form([]),
    cond_value: list[str] = Form([]),
    act_type: list[str] = Form([]),
    act_value: list[str] = Form([]),
    act_text: list[str] = Form([]),
    act_person: list[str] = Form([]),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/rules?error=csrf")
    hid = user["household_id"]
    try:
        conditions = _rule_conditions_list(cond_field, cond_op, cond_value)
        actions = _rule_actions_list(act_type, act_value, act_text, act_person)
        if not name.strip():
            raise ValueError("Give the rule a name.")
        rule_id = rules.create_rule(hid, name, conditions, actions[0]["type"],
                                    actions[0].get("value"), apply_to, actions=actions)
    except ValueError as exc:
        return redirect(f"/settings/rules?error={quote(str(exc))}")
    audit("rule.created", request, user, rule=rule_id)
    return redirect(f"/settings/rules?created={rule_id}")


@app.post("/settings/rules/{rule_id}/update")
def rule_builder_update(
    request: Request,
    rule_id: int,
    csrf: str = Form(""),
    name: str = Form(""),
    apply_to: str = Form("uncategorized"),
    cond_field: list[str] = Form([]),
    cond_op: list[str] = Form([]),
    cond_value: list[str] = Form([]),
    act_type: list[str] = Form([]),
    act_value: list[str] = Form([]),
    act_text: list[str] = Form([]),
    act_person: list[str] = Form([]),
):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/rules?error=csrf")
    hid = user["household_id"]
    try:
        conditions = _rule_conditions_list(cond_field, cond_op, cond_value)
        actions = _rule_actions_list(act_type, act_value, act_text, act_person)
        rules.update_rule(hid, rule_id, name=name.strip()[:80], conditions_json=json.dumps(conditions),
                          action_type=actions[0]["type"], action_value=actions[0].get("value"),
                          actions_json=json.dumps(actions), apply_to=apply_to)
    except ValueError as exc:
        return redirect(f"/settings/rules?error={quote(str(exc))}")
    audit("rule.updated", request, user, rule=rule_id)
    return redirect(f"/settings/rules?updated={rule_id}")


@app.post("/settings/rules/preview")
def rule_builder_preview(
    request: Request,
    csrf: str = Form(""),
    apply_to: str = Form("uncategorized"),
    cond_field: list[str] = Form([]),
    cond_op: list[str] = Form([]),
    cond_value: list[str] = Form([]),
):
    """How many existing transactions this condition set would touch, before saving."""
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False, "error": "Sign in."}, status_code=401)
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
    try:
        conditions = _rule_conditions_list(cond_field, cond_op, cond_value)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    result = rules.preview(user["household_id"], conditions, apply_to, sample=3)
    return JSONResponse({"ok": True, "count": result["count"],
                         "sample": [{"merchant": t.get("merchant"), "amount_cents": t.get("amount_cents"),
                                     "effective_on": t.get("effective_on")}
                                    for t in result["sample"]]})


@app.post("/settings/rules/{rule_id}/toggle")
def rule_builder_toggle(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        rule = rules.get_rule(user["household_id"], rule_id)
        if rule:
            rules.update_rule(user["household_id"], rule_id, enabled=0 if rule["enabled"] else 1)
    return redirect("/settings/rules")


@app.post("/settings/rules/{rule_id}/move")
def rule_builder_move(request: Request, rule_id: int, csrf: str = Form(""), direction: str = Form("up")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        rules.move_rule(user["household_id"], rule_id, "up" if direction == "up" else "down")
    return redirect("/settings/rules")


@app.post("/settings/rules/reorder")
def rule_builder_reorder(request: Request, csrf: str = Form(""), order: str = Form("")):
    """Persist a drag order posted as a comma-separated id list."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    ids = [int(part) for part in order.split(",") if part.strip().isdigit()]
    if csrf_ok(request, csrf) and ids:
        rules.reorder_rules(user["household_id"], ids)
        audit("rule.reordered", request, user, count=len(ids))
    if _wants_json(request):
        return JSONResponse({"ok": True})
    return redirect("/settings/rules")


@app.post("/settings/rules/{rule_id}/apply")
def rule_builder_apply(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/rules")
    count = rules.run_history(user["household_id"], rule_id)
    audit("rule.applied", request, user, rule=rule_id, count=count)
    return redirect(f"/settings/rules?applied={count}")


@app.post("/settings/rules/{rule_id}/delete")
def rule_builder_delete(request: Request, rule_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        rules.delete_rule(user["household_id"], rule_id)
        audit("rule.deleted", request, user, rule=rule_id)
    return redirect("/settings/rules?deleted=1")


@app.post("/settings/merchants/{merchant_id}/recurring")
def merchant_recurring(request: Request, merchant_id: int, csrf: str = Form(""), value: str = Form("1")):
    """Flag a merchant as recurring — the ledger filter reads it; the detector may also set it."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        db.execute("UPDATE merchants SET recurring = ?, updated_at = ?"
                   " WHERE id = ? AND household_id = ?",
                   (1 if value != "0" else 0, db.utcnow(), merchant_id, user["household_id"]))
    return redirect("/settings/merchants")


@app.post("/settings/merchants/{merchant_id}/rename")
def merchant_rename(request: Request, merchant_id: int, csrf: str = Form(""), name: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/merchants?error=csrf")
    try:
        moved = txledger.rename_merchant(user["household_id"], merchant_id, name, user_id=user["id"])
    except ValueError as exc:
        return redirect(f"/settings/merchants?error={quote(str(exc))}")
    audit("merchant.renamed", request, user, merchant=merchant_id, rows=moved)
    return redirect(f"/settings/merchants?renamed={moved}")


@app.post("/settings/merchants/{from_id}/merge")
def merchant_merge(request: Request, from_id: int, csrf: str = Form(""), to_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/merchants?error=csrf")
    if not to_id.isdigit():
        return redirect("/settings/merchants?error=Pick+the+merchant+to+keep.")
    try:
        moved = txledger.merge_merchants(user["household_id"], from_id, int(to_id), user_id=user["id"])
    except ValueError as exc:
        return redirect(f"/settings/merchants?error={quote(str(exc))}")
    audit("merchant.merged", request, user, source=from_id, target=int(to_id), rows=moved)
    return redirect(f"/settings/merchants?merged={moved}")


@app.post("/settings/merchants/merge/undo")
def merchant_merge_undo(request: Request, csrf: str = Form(""), merge_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf) or not merge_id.isdigit():
        return redirect("/settings/merchants")
    try:
        moved = txledger.undo_merge(user["household_id"], int(merge_id), user_id=user["id"])
    except ValueError as exc:
        return redirect(f"/settings/merchants?error={quote(str(exc))}")
    audit("merchant.merge_undone", request, user, merge=int(merge_id), rows=moved)
    return redirect(f"/settings/merchants?unmerged={moved}")


@app.post("/settings/tags")
def tag_create(request: Request, csrf: str = Form(""), name: str = Form(""), color: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/tags?error=csrf")
    try:
        txledger.create_tag(user["household_id"], name, color)
    except ValueError as exc:
        return redirect(f"/settings/tags?error={quote(str(exc))}")
    audit("tag.created", request, user, name=name[:40])
    return redirect("/settings/tags?saved=1")


@app.post("/settings/tags/{tag_id}")
def tag_update(request: Request, tag_id: int, csrf: str = Form(""), name: str = Form(""),
               color: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/tags?error=csrf")
    try:
        txledger.rename_tag(user["household_id"], tag_id, name, color or None)
    except ValueError as exc:
        return redirect(f"/settings/tags?error={quote(str(exc))}")
    audit("tag.renamed", request, user, tag=tag_id)
    return redirect("/settings/tags?saved=1")


@app.post("/settings/tags/{tag_id}/delete")
def tag_delete(request: Request, tag_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        used = txledger.delete_tag(user["household_id"], tag_id)
        audit("tag.deleted", request, user, tag=tag_id, used=used)
    return redirect("/settings/tags?deleted=1")



@app.post("/aliases")
def alias_create(request: Request, csrf: str = Form(""), raw: str = Form(""), alias: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        try:
            rules.set_alias(user["household_id"], raw, alias)
        except ValueError:
            pass
    return redirect("/rules")


@app.post("/aliases/apply")
def alias_apply(request: Request, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/rules")
    changed = rules.apply_alias_to_history(user["household_id"])
    audit("alias.applied", request, user, changed=changed)
    return redirect(f"/rules?aliased={changed}")


# ---------------------------------------------------------------- CSV import
@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    return render(request, "import_upload.html",
                  accounts=networth.list_accounts(hid),
                  profiles=csv_import.list_profiles(hid))


@app.post("/import/upload", response_class=HTMLResponse)
async def import_upload(request: Request, csrf: str = Form(""), account_id: str = Form(""),
                        file: UploadFile = File(...), profile_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/import?error=csrf")
    account = networth.get_account(user["household_id"], int(account_id)) if account_id.isdigit() else None
    if account is None:
        return redirect("/import?error=account")
    content = b""
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        content += chunk
        if len(content) > csv_import.MAX_BYTES:
            return redirect("/import?error=That+file+is+larger+than+10+MB.")
    try:
        token = csv_import.save_upload(file.filename or "import.csv", content)
        data = csv_import.read_rows(token)
    except csv_import.ImportError_ as exc:
        return redirect(f"/import?error={str(exc).replace(' ', '+')}")

    guess = csv_import.guess_columns(data["header"], data["rows"])
    mapping = {"date_format": csv_import.guess_date_format(data["rows"], guess["date_col"] or 0), **guess}
    if profile_id.isdigit():
        profile = next((p for p in csv_import.list_profiles(user["household_id"])
                        if p["id"] == int(profile_id)), None)
        if profile:
            mapping.update(csv_import.profile_mapping(profile))
            mapping["date_format"] = profile["date_format"]
    return render(request, "import_map.html", token=token, account=account, data=data,
                  mapping=mapping, profiles=csv_import.list_profiles(user["household_id"]),
                  filename=file.filename or "import.csv")


@app.post("/import/preview", response_class=HTMLResponse)
async def import_preview(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/import?error=csrf")
    account = networth.get_account(user["household_id"], int(form.get("account_id") or 0))
    if account is None:
        return redirect("/import?error=account")
    mapping = _mapping_from(form)
    try:
        preview = csv_import.build_preview(str(form.get("token")), account["id"], mapping)
        data = csv_import.read_rows(str(form.get("token")))
    except csv_import.ImportError_ as exc:
        return redirect(f"/import?error={str(exc).replace(' ', '+')}")
    return render(request, "import_preview.html", preview=preview, account=account, mapping=mapping,
                  token=str(form.get("token")), filename=str(form.get("filename") or "import.csv"),
                  profile_name=str(form.get("profile_name") or ""), data=data)


@app.post("/import/commit")
async def import_commit(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/import?error=csrf")
    account = networth.get_account(user["household_id"], int(form.get("account_id") or 0))
    if account is None:
        return redirect("/import?error=account")
    mapping = _mapping_from(form)
    profile_id = None
    profile_name = str(form.get("profile_name") or "").strip()
    if profile_name:
        profile_id = csv_import.save_profile(user["household_id"], profile_name, account["id"], mapping)
    try:
        result = csv_import.commit(str(form.get("token")), user["household_id"], account["id"], mapping,
                                   profile_id=profile_id, filename=str(form.get("filename") or ""))
    except csv_import.ImportError_ as exc:
        return redirect(f"/import?error={str(exc).replace(' ', '+')}")
    audit("import.committed", request, user, **result)
    return redirect(f"/transactions?imported={result['imported']}&dupes={result['duplicates']}")


def _mapping_from(form) -> dict:
    def idx(key: str):
        value = str(form.get(key) or "").strip()
        return int(value) if value.isdigit() else None

    return {
        "date_col": idx("date_col"),
        "desc_col": idx("desc_col"),
        "amount_col": idx("amount_col"),
        "debit_col": idx("debit_col"),
        "credit_col": idx("credit_col"),
        "category_col": idx("category_col"),
        "memo_col": idx("memo_col"),
        "date_format": str(form.get("date_format") or "%m/%d/%Y"),
        "invert_sign": bool(form.get("invert_sign")),
    }


# ---------------------------------------------------------------- Import from Monarch
MONARCH_STEPS = ("upload", "accounts", "categories", "review")


def _monarch_extra(hid: int) -> dict:
    """The pickers every wizard step needs: Stand accounts, account types, category groups."""
    accounts = [dict(a) for a in networth.list_accounts(hid)]
    groups = [dict(g, rows=g["categories"]) for g in categories.by_group(hid)]
    types = [(key, label) for key, label in networth.TYPE_LABELS.items()
             if key in ("checking", "savings", "credit_card", "loan", "mortgage", "brokerage",
                        "retirement", "529", "crypto", "real_estate", "other_asset")]
    return {"accounts_choices": accounts, "account_types": types, "groups": groups}


def _monarch_map_path(token: str):
    return csv_import.imports_dir() / f"{token}.map.json"


def _monarch_save_map(token: str, payload: dict) -> None:
    path = _monarch_map_path(token)
    path.write_text(json.dumps(payload, default=str), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _monarch_load_map(token: str) -> dict:
    path = _monarch_map_path(token)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def _monarch_cleanup(token: str, bal_token: str = "") -> None:
    """Delete the uploads and the decision file the moment the import is applied."""
    for candidate in (token, bal_token):
        if not candidate:
            continue
        try:
            csv_import.file_path(candidate).unlink()
        except Exception:
            pass
        try:
            _monarch_map_path(candidate).unlink()
        except OSError:
            pass


def _monarch_account_counts(parsed: dict) -> list[dict]:
    counts: dict[str, dict] = {}
    for row in parsed["rows"]:
        entry = counts.setdefault(row["account"], {"label": row["account"], "count": 0,
                                                   "first_on": row["date"], "last_on": row["date"]})
        entry["count"] += 1
        entry["first_on"] = min(entry["first_on"], row["date"])
        entry["last_on"] = max(entry["last_on"], row["date"])
    return sorted(counts.values(), key=lambda r: (-r["count"], r["label"]))


def _monarch_category_counts(parsed: dict) -> list[dict]:
    counts: dict[str, int] = {}
    for row in parsed["rows"]:
        name = row["category"] or ""
        counts[name] = counts.get(name, 0) + 1
    return [{"name": name, "count": n} for name, n in counts.items()]


@app.get("/settings/data/import/monarch", response_class=HTMLResponse)
def monarch_import_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    return render(request, "import_monarch.html", **_monarch_extra(hid), step="upload", token="", bal_token="",
                  parsed=None, accounts=[], categories=[], plan=None, batch=None,
                  history=monarch_import.history(hid), error=request.query_params.get("error", ""),
                  balances=None, result=None, step_index=1, acct_values={}, cat_values={},
                  filename="")


@app.post("/settings/data/import/monarch/upload", response_class=HTMLResponse)
async def monarch_import_upload(request: Request, csrf: str = Form(""),
                                file: UploadFile = File(default=None),
                                balances: UploadFile = File(default=None)):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/data/import/monarch?error=csrf")
    hid = user["household_id"]
    if file is None or not (file.filename or "").strip():
        return redirect("/settings/data/import/monarch?error=Pick+the+transactions+CSV.")
    content = b""
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        content += chunk
        if len(content) > csv_import.MAX_BYTES:
            return redirect("/settings/data/import/monarch?error=That+file+is+larger+than+10+MB.")
    try:
        parsed = monarch_import.parse_transactions(content)
    except csv_import.ImportError_ as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    except monarch_import.ImportError_ as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    token = csv_import.save_upload(file.filename or "monarch.csv", content)
    bal_token = ""
    balance_summary = None
    if balances is not None and (balances.filename or "").strip():
        bal_content = b""
        while True:
            chunk = await balances.read(64 * 1024)
            if not chunk:
                break
            bal_content += chunk
            if len(bal_content) > csv_import.MAX_BYTES:
                return redirect(
                    "/settings/data/import/monarch?error=The+balances+file+is+larger+than+10+MB.")
        balance_summary = monarch_import.parse_balances(bal_content)
        if balance_summary.get("recognised"):
            bal_token = csv_import.save_upload(balances.filename or "balances.csv", bal_content)
    accounts = monarch_import.suggest_accounts(hid, _monarch_account_counts(parsed))
    _monarch_save_map(token, {"balances_token": bal_token,
                              "accounts": [dict(a["suggested"], label=a["label"]) for a in accounts]})
    audit("monarch.parsed", request, user, rows=len(parsed["rows"]),
          accounts=len(accounts), balances=bool(bal_token))
    return render(request, "import_monarch.html", **_monarch_extra(hid), step="accounts", token=token,
                  bal_token=bal_token, parsed=parsed, accounts=accounts,
                  categories=[], plan=None, batch=None, history=[], error="",
                  balances=balance_summary, result=None, step_index=2,
                  acct_values={}, cat_values={}, filename=file.filename or "monarch.csv")


@app.post("/settings/data/import/monarch/accounts", response_class=HTMLResponse)
async def monarch_import_accounts(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/settings/data/import/monarch?error=csrf")
    hid = user["household_id"]
    token = str(form.get("token") or "")
    bal_token = str(form.get("bal_token") or "")
    try:
        parsed = monarch_import.parse_transactions(csv_import.file_path(token).read_bytes())
    except (csv_import.ImportError_, monarch_import.ImportError_) as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    accounts = monarch_import.suggest_accounts(hid, _monarch_account_counts(parsed))
    acct_map = monarch_import.account_map_from_form(form, accounts)
    categories_rows = monarch_import.suggest_categories(hid, _monarch_category_counts(parsed))
    _monarch_save_map(token, {
        "balances_token": bal_token,
        "filename": str(form.get("filename") or ""),
        "accounts": [dict(acct_map[a["label"]], label=a["label"]) for a in accounts],
        "categories": [dict(c["suggested"], name=c["name"]) for c in categories_rows],
    })
    return render(request, "import_monarch.html", **_monarch_extra(hid), step="categories", token=token,
                  bal_token=bal_token, parsed=parsed, accounts=accounts,
                  categories=categories_rows, plan=None, batch=None, history=[], error="",
                  balances=None, result=None, step_index=3, acct_values={}, cat_values={},
                  filename=str(form.get("filename") or ""))


@app.post("/settings/data/import/monarch/categories", response_class=HTMLResponse)
async def monarch_import_categories(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/settings/data/import/monarch?error=csrf")
    hid = user["household_id"]
    token = str(form.get("token") or "")
    bal_token = str(form.get("bal_token") or "")
    try:
        parsed = monarch_import.parse_transactions(csv_import.file_path(token).read_bytes())
    except (csv_import.ImportError_, monarch_import.ImportError_) as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    accounts = monarch_import.suggest_accounts(hid, _monarch_account_counts(parsed))
    categories_rows = monarch_import.suggest_categories(hid, _monarch_category_counts(parsed))
    acct_map = monarch_import.account_map_from_form(form, accounts)
    cat_map = monarch_import.category_map_from_form(form, categories_rows)
    saved = _monarch_load_map(token)
    saved.update({
        "balances_token": bal_token,
        "filename": str(form.get("filename") or saved.get("filename") or ""),
        "accounts": [dict(acct_map[a["label"]], label=a["label"]) for a in accounts],
        "categories": [dict(cat_map[c["name"]], name=c["name"]) for c in categories_rows],
    })
    _monarch_save_map(token, saved)
    plan = monarch_import.build_plan(hid, parsed, acct_map, cat_map,
                                     filename=saved.get("filename") or "")
    balance_plan = None
    if bal_token:
        try:
            raw = monarch_import.parse_balances(csv_import.file_path(bal_token).read_bytes())
        except csv_import.ImportError_:
            raw = {"recognised": False}
        if raw.get("recognised"):
            balance_plan = monarch_import.plan_balances(hid, raw, acct_map)
    return render(request, "import_monarch.html", **_monarch_extra(hid), step="review", token=token,
                  bal_token=bal_token, parsed=None, accounts=accounts, categories=categories_rows,
                  plan=plan, batch=None, history=[], error="", balances=balance_plan,
                  result=None, step_index=4, acct_values={}, cat_values={},
                  filename=saved.get("filename") or "")


@app.post("/settings/data/import/monarch/apply")
async def monarch_import_apply(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/settings/data/import/monarch?error=csrf")
    hid = user["household_id"]
    token = str(form.get("token") or "")
    bal_token = str(form.get("bal_token") or "")
    saved = _monarch_load_map(token)
    if not saved:
        return redirect("/settings/data/import/monarch?error=That+upload+expired.+Start+again.")
    try:
        parsed = monarch_import.parse_transactions(csv_import.file_path(token).read_bytes())
    except (csv_import.ImportError_, monarch_import.ImportError_) as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    acct_map = {row["label"]: dict(row) for row in saved.get("accounts") or []}
    cat_map = {row["name"]: dict(row) for row in saved.get("categories") or []}
    plan = monarch_import.build_plan(hid, parsed, acct_map, cat_map,
                                     filename=saved.get("filename") or "")
    result = monarch_import.apply(hid, plan, user_id=user["id"],
                                  filename=saved.get("filename") or "monarch.csv")
    if bal_token:
        try:
            raw = monarch_import.parse_balances(csv_import.file_path(bal_token).read_bytes())
        except csv_import.ImportError_:
            raw = {"recognised": False}
        if raw.get("recognised"):
            balance_plan = monarch_import.plan_balances(hid, raw, acct_map)
            result["balances_written"] = monarch_import.apply_balances(hid, balance_plan)
            result["balances_skipped"] = (balance_plan["skipped_existing"]
                                          + balance_plan["skipped_live"])
    audit("monarch.imported", request, user, batch=result["batch_id"],
          imported=result["imported"], matched=result["matched"], enriched=result["enriched"])
    _monarch_cleanup(token, bal_token)
    return redirect(f"/settings/data/import/history?batch={result['batch_id']}&done=1")


@app.get("/settings/data/import/history", response_class=HTMLResponse)
def monarch_import_history(request: Request, batch: int = 0, done: int = 0):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    today = db.local_now().date()
    month_start = today.replace(day=1).isoformat()
    return render(request, "import_history.html", history=monarch_import.history(hid),
                  batch=monarch_import.latest_batch(hid, batch) if batch else None,
                  done=bool(done), undone=request.query_params.get("undone"),
                  month_key=budgets.month_key(""), month_totals=spend.totals(hid, month_start, today.isoformat()),
                  ledger_rows=db.query_one(
                      "SELECT count(*) AS n FROM transactions WHERE household_id = ?"
                      " AND deleted_at IS NULL", (hid,))["n"],
                  net=networth.totals(networth.list_accounts(hid)),
                  error=request.query_params.get("error", ""))


@app.post("/settings/data/import/history/{batch_id}/undo")
def monarch_import_undo(request: Request, batch_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/data/import/history?error=csrf")
    hid = user["household_id"]
    try:
        result = monarch_import.undo(hid, batch_id)
    except monarch_import.ImportError_ as exc:
        return redirect(f"/settings/data/import/history?error={quote(str(exc))}")
    audit("monarch.undone", request, user, batch=batch_id, removed=result["removed"],
          restored=result["restored"], **result["dropped"])
    return redirect(f"/settings/data/import/history?undone={result['removed']}")



# ---------------------------------------------------------------- budgets
BUDGET_VIEWS = ("month", "year", "decade")


def _budget_view(value: str | None) -> str:
    return value if value in BUDGET_VIEWS else "month"


def _budget_context(request, user, month: str = "", view: str = "", year: str = "") -> dict:
    """Everything the Budget page needs, in one place (the page and its JSON replies)."""
    hid = user["household_id"]
    today = db.local_now().date()
    key = budgets.month_key(month)
    chosen = _budget_view(view)
    g = budgets.grid(hid, key, today=today)
    collapsed = uistate.collapsed(user["id"])
    hide_zero = uistate.hide_zero(user["id"])
    g["groups"] = budgets.group_rows(g["rows"], collapsed=collapsed, hide_zero=hide_zero)
    income = budgets.income_section(hid, key, g)
    panel = budgets.panel_data(hid, g, income)
    anchor_year = budgets.parse_month(key)[0]
    year_value = budgets.parse_month(key)[0]
    if str(year or "").strip()[:4].isdigit():
        year_value = max(2000, min(2100, int(str(year)[:4])))
    return {
        "g": g,
        "safe": panel["safe"],
        "panel": panel,
        "income": income,
        "view": chosen,
        "views": [{"key": k, "label": k.title(), "active": k == chosen}
                  for k in BUDGET_VIEWS],
        "year_grid": (budgets.year_grid(hid, year_value, today=today)
                      if chosen == "year" else None),
        "decade_grid": (budgets.decade_grid(hid, (year_value // 10) * 10, today=today)
                        if chosen == "decade" else None),
        "budget_year": year_value,
        "anchor_year": anchor_year,
        "collapsed": collapsed,
        "hide_zero": hide_zero,
        "unbudgeted": budgets.unbudgeted_rows(g),
        "copied": request.query_params.get("copied"),
        "auto": request.query_params.get("auto"),
        "error": request.query_params.get("error"),
        "undo_id": request.query_params.get("undo"),
        "copy_previous": budgets.copy_previous_enabled(hid),
        "hidden_cats": categories.hidden_from_budget(hid),
        "today": today.isoformat(),
    }


@app.get("/budget", response_class=HTMLResponse)
def budget_page(request: Request, month: str = "", view: str = "", year: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    # A GET never writes: seeding last month's plan is an explicit action
    # (POST /budget/copy) so a stale or hand-typed link cannot create rows.
    ctx = _budget_context(request, user, month, view, year)
    return render(request, "budget.html", **ctx)


def _budget_json(user, ctx: dict, **extra) -> JSONResponse:
    """The readouts the inline editor rewrites, without a reload."""
    g, panel = ctx["g"], ctx["panel"]
    payload = {
        "ok": True,
        "month": g["month"],
        "budgeted_cents": g["budgeted_cents"],
        "spent_cents": g["all_spent_cents"],
        "expected_income_cents": g["expected_income_cents"],
        "left_to_budget_cents": g["left_to_budget_cents"],
        "carry_cents": g["carry_cents"],
        "budgeted": money.format_money(g["budgeted_cents"]),
        "spent": money.format_money(g["all_spent_cents"]),
        "expected_income": money.format_money(g["expected_income_cents"]),
        "left_to_budget": (money.format_money(g["left_to_budget_cents"])
                           if g["left_to_budget_cents"] is not None else "—"),
        "panel": {k: panel[k] for k in ("income", "expense", "left_to_budget_cents")},
        "unbudgeted_count": len(budgets.unbudgeted_rows(g)),
    }
    payload.update(extra)
    return JSONResponse(payload)


@app.post("/budget/set")
async def budget_set(request: Request):
    """The inline planned cell: one category, one month, saved on blur or Enter.

    `future=1` pushes the same plan into every future month (the "apply to all future
    months" option in the editor). Either way the previous state is recorded in
    `budget_applies`, so the undo toast restores it exactly.
    """
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return JSONResponse({"ok": False, "error": "Session expired. Try again."}, status_code=400)
    hid = user["household_id"]
    month = budgets.month_key(str(form.get("month") or ""))
    try:
        category_id = int(str(form.get("category_id") or 0))
    except ValueError:
        category_id = 0
    raw = str(form.get("cents") or "").strip()
    cents = 0 if raw in ("", "0", "$0", "0.00") else money.parse_money(raw)
    if cents is None or cents < 0:
        return JSONResponse({"ok": False, "error": "That amount is not a number."}, status_code=400)
    future = str(form.get("future") or "") in {"1", "on", "true"}
    try:
        result = budgets.apply_plan(hid, month, category_id, cents, future=future)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    audit("budget.plan_set", request, user, month=month, category=category_id,
          cents=cents, future=future)
    ctx = _budget_context(request, user, month)
    row = next((r for r in ctx["g"]["rows"] if r["id"] == category_id), None)
    return _budget_json(user, ctx, apply_id=result["apply_id"], months=result["months"],
                        category_id=category_id, future=future,
                        row=({"budget_cents": row["budget_cents"],
                              "remaining_cents": row["remaining_cents"],
                              "pct": row["pct"]} if row else None))


@app.post("/budget/undo/{apply_id}")
def budget_undo(request: Request, apply_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
        return redirect("/budget?error=csrf")
    restored = budgets.undo_apply(user["household_id"], apply_id)
    audit("budget.plan_undone", request, user, apply=apply_id, months=restored)
    if _wants_json(request):
        ctx = _budget_context(request, user, request.query_params.get("month", ""))
        return _budget_json(user, ctx, restored=restored)
    return redirect(f"/budget?month={budgets.month_key(request.query_params.get('month', ''))}")


@app.post("/budget/rollover")
def budget_rollover(request: Request, csrf: str = Form(""), month: str = Form(""),
                    category_id: int = Form(0), enabled: str = Form("")):
    """Rollover, per category. The envelope's own flag — no second definition."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    budgets.set_rollover(user["household_id"], target, category_id, bool(enabled))
    audit("budget.rollover", request, user, month=target, category=category_id,
          enabled=bool(enabled))
    if _wants_json(request):
        ctx = _budget_context(request, user, target)
        return _budget_json(user, ctx, category_id=category_id, rollover=bool(enabled))
    return redirect(f"/budget?month={target}")


@app.post("/budget/collapse")
async def budget_collapse(request: Request):
    """Remember a collapsed group per user — in the database, never localStorage."""
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired."}, status_code=400)
        return redirect("/budget?error=csrf")
    group = str(form.get("group") or "").strip()[:60]
    collapsed = str(form.get("collapsed") or "") in {"1", "on", "true"}
    if group:
        uistate.set_collapsed(user["id"], group, collapsed)
    if _wants_json(request):
        return JSONResponse({"ok": True, "group": group, "collapsed": collapsed})
    month = budgets.month_key(str(form.get("month") or request.query_params.get("month") or ""))
    return redirect(f"/budget?month={month}")


@app.post("/budget/settings")
async def budget_settings(request: Request):
    """The Settings popover: what the table shows. Saved per user, in the database."""
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/budget?error=csrf")
    month = budgets.month_key(str(form.get("month") or ""))
    view = _budget_view(str(form.get("view") or ""))
    uistate.set_hide_zero(user["id"], str(form.get("hide_zero") or "") in {"1", "on", "true"})
    audit("budget.settings", request, user, month=month)
    if _wants_json(request):
        return JSONResponse({"ok": True, "hide_zero": uistate.hide_zero(user["id"])})
    return redirect(f"/budget?month={month}&view={view}")


@app.post("/budget/hide")
def budget_hide(request: Request, csrf: str = Form(""), month: str = Form(""),
                category_id: int = Form(0)):
    """Take a category off the Budget tab — it stays usable in the ledger's filters."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    categories.set_budget_hidden(user["household_id"], category_id, True)
    audit("budget.category_hidden", request, user, month=target, category=category_id)
    return redirect(f"/budget?month={target}")


@app.post("/budget/unhide")
def budget_unhide(request: Request, csrf: str = Form(""), month: str = Form(""),
                  category_id: int = Form(0)):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    categories.set_budget_hidden(user["household_id"], category_id, False)
    audit("budget.category_shown", request, user, month=target, category=category_id)
    return redirect(f"/budget?month={target}")


@app.post("/budget/copy-previous")
def budget_copy_previous_toggle(request: Request, csrf: str = Form(""), month: str = Form(""),
                                enabled: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    hid = user["household_id"]
    budgets.set_copy_previous(hid, bool(enabled))
    if enabled:
        budgets.fill_from_previous(hid, target)
    audit("budget.copy_previous", request, user, month=target, enabled=bool(enabled))
    return redirect(f"/budget?month={target}")


@app.post("/budget/save")
async def budget_save(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/budget?error=csrf")
    hid = user["household_id"]
    month = budgets.month_key(str(form.get("month") or ""))

    # Parse the whole form before writing anything: a typo in one cell must not
    # leave the other cells saved and this envelope silently deleted.
    writes: list[tuple[int, int]] = []
    bad = ""
    for key in form.keys():
        if not key.startswith("cat_"):
            continue
        try:
            category_id = int(key.split("_", 1)[1])
        except ValueError:
            bad = key
            break
        raw = str(form.get(key) or "").strip()
        cents = 0 if not raw else money.parse_money(raw)
        if cents is None or cents < 0:
            bad = key
            break
        writes.append((category_id, cents))

    income_raw = str(form.get("expected_income") or "").strip()
    income = 0 if not income_raw else money.parse_money(income_raw)
    if income is None or income < 0:
        bad = bad or "expected_income"

    if bad:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "That amount is not a number.",
                                 "field": bad}, status_code=400)
        return redirect(f"/budget?month={month}&error=amount")

    for category_id, cents in writes:
        # Zero means "no budget for this category" — drop the row entirely.
        if cents == 0:
            db.execute("DELETE FROM budgets WHERE household_id = ? AND month = ? AND category_id = ?",
                       (hid, month, category_id))
            continue
        try:
            budgets.set_budget(hid, month, category_id, cents)
        except ValueError:
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "That category is not available."},
                                    status_code=400)
            return redirect(f"/budget?month={month}&error=category")
    budgets.set_income(hid, month, income)
    audit("budget.saved", request, user, month=month)
    if _wants_json(request):
        g = budgets.grid(hid, month)
        return JSONResponse({
            "ok": True,
            "month": month,
            "budgeted_cents": g["budgeted_cents"],
            "spent_cents": g["all_spent_cents"],
            "expected_income_cents": g["expected_income_cents"],
            "actual_income_cents": g["actual_income_cents"],
            "income_remaining_cents": int(g["expected_income_cents"] or 0)
                                     - int(g["actual_income_cents"] or 0),
            "left_to_budget_cents": g["left_to_budget_cents"],
        })
    return redirect(f"/budget?month={month}")


@app.get("/budget/export.csv")
def budget_export(request: Request, month: str = "", view: str = ""):
    """The budget as a file: every row's plan, actual and remaining, plus the totals."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    g = budgets.grid(hid, budgets.month_key(month))
    income = budgets.income_section(hid, g["month"], g)

    def _safe(value) -> str:
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Month", g["month"]])
    writer.writerow(["Category", "Group", "Planned", "Actual", "Remaining", "Rollover"])
    writer.writerow(["Expected income", "Income", money.cents_to_decimal(income["planned_cents"]),
                     money.cents_to_decimal(income["actual_cents"]),
                     money.cents_to_decimal(income["remaining_cents"]), ""])
    for row in g["rows"]:
        writer.writerow([_safe(row["name"]), _safe(row["group"]),
                         money.cents_to_decimal(row["budget_cents"]),
                         money.cents_to_decimal(row["spent_cents"]),
                         money.cents_to_decimal(row["remaining_cents"]),
                         "yes" if row["rollover"] else ""])
    writer.writerow([])
    writer.writerow(["Total planned", money.cents_to_decimal(g["budgeted_cents"])])
    writer.writerow(["Total actual", money.cents_to_decimal(g["all_spent_cents"])])
    if g["left_to_budget_cents"] is not None:
        writer.writerow(["Left to budget", money.cents_to_decimal(g["left_to_budget_cents"])])
    audit("budget.exported", request, user, month=g["month"], rows=len(g["rows"]))
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="banana-stand-budget-{g["month"]}.csv"'},
    )


@app.post("/budget/copy")
def budget_copy(request: Request, csrf: str = Form(""), month: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    copied = budgets.copy_month(user["household_id"], budgets.shift_month(target, -1), target)
    audit("budget.copied", request, user, month=target, count=copied)
    return redirect(f"/budget?month={target}&copied={copied}")


@app.post("/budget/auto")
def budget_auto(request: Request, csrf: str = Form(""), month: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/budget?error=csrf")
    target = budgets.month_key(month)
    count = budgets.auto_budget(user["household_id"], target)
    audit("budget.auto", request, user, month=target, count=count)
    return redirect(f"/budget?month={target}&auto={count}")



# ---------------------------------------------------------------- bills + forecast
@app.get("/bills", response_class=HTMLResponse)
def bills_page(request: Request, month: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    key = month if budgets.month_key(month) == month else budgets.month_key()
    all_rows = recurring.list_recurring(hid)
    first, last = budgets.month_bounds(key)
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    schedule: list[dict] = []
    seen: set[int] = set()
    income_total = bill_total = 0
    for row in all_rows:
        if row["status"] == "ended":
            continue
        for due in recurring.occurrences_between(row, start, end):
            schedule.append({"due": due, "row": row, "first": row["id"] not in seen})
            seen.add(row["id"])
            if row["kind"] == "income":
                income_total += row["amount_cents"]
            else:
                bill_total += row["amount_cents"]
    schedule.sort(key=lambda e: (e["due"], e["row"]["name"].lower()))
    cat_names = {c["id"]: c["name"] for c in categories.list_categories(hid)}
    def _listed(rows, kind):
        out = []
        for r in rows:
            if r["kind"] != kind or r["status"] in ("ended", "ignored"):
                continue
            item = dict(r)
            item["category_name"] = cat_names.get(r["category_id"], "")
            item["cadence_label"] = recurring.CADENCES.get(r["cadence"], ("Monthly", 30))[0]
            out.append(item)
        out.sort(key=lambda r: (r["next_due_on"], r["name"].lower()))
        return out
    bill_items = _listed(all_rows, "bill")
    income_items = _listed(all_rows, "income")
    by_day: dict[str, list[dict]] = {}
    for e in schedule:
        by_day.setdefault(e["due"].isoformat(), []).append(e)
    today_iso = db.local_today().isoformat()
    weeks: list[list[dict | None]] = []
    for week in budgets.month_grid(key):
        cells: list[dict | None] = []
        for cell in week:
            if cell is None:
                cells.append(None)
                continue
            items = []
            for e in by_day.get(cell["iso"], []):
                row = e["row"]
                items.append({
                    "id": row["id"],
                    "name": row["name"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "varies": bool(row["amount_varies"]),
                    "cadence": recurring.CADENCES[row["cadence"]][0],
                    "amount_cents": row["amount_cents"],
                    "amount": money.format_money(row["amount_cents"]),
                    "first": e["first"],
                })
            income_count = sum(1 for i in items if i["kind"] == "income")
            cells.append({
                **cell,
                "items": items,
                "income_count": income_count,
                "bill_count": len(items) - income_count,
                "is_today": cell["iso"] == today_iso,
            })
        weeks.append(cells)
    return render(
        request, "bills.html",
        month=key, label=budgets.month_label(key),
        prev=budgets.shift_month(key, -1), next=budgets.shift_month(key, 1),
        is_current=key == budgets.month_key(),
        schedule=schedule, weeks=weeks, income_total=income_total, bill_total=bill_total,
        bill_items=bill_items, income_items=income_items,
        suggested_count=sum(1 for r in all_rows if r["status"] == "suggested"),
        ended=[r for r in all_rows if r["status"] == "ended"],
        cats=categories.list_categories(hid),
        accounts=networth.list_accounts(hid),
        cadences=recurring.CADENCES,
        scanned=request.query_params.get("scanned"),
        saved=request.query_params.get("saved"),
    )


@app.post("/bills/scan")
def bills_scan(request: Request, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/bills?error=csrf")
    added = recurring.scan(user["household_id"])
    audit("recurring.scanned", request, user, added=added)
    return redirect(f"/bills?scanned={added}")


@app.get("/bills/new", response_class=HTMLResponse)
def bill_new_page(request: Request, kind: str = "bill"):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    return render(request, "bill_form.html", rec=None, kind=kind,
                  cats=categories.list_categories(hid),
                  accounts=networth.list_accounts(hid),
                  cadences=recurring.CADENCES,
                  today=db.local_now().date().isoformat())


@app.post("/bills/new")
def bill_new(request: Request, csrf: str = Form(""), name: str = Form(""),
             amount: str = Form(""), cadence: str = Form("monthly"),
             next_due_on: str = Form(""), kind: str = Form("bill"),
             category_id: str = Form(""), account_id: str = Form(""), notes: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/bills/new?error=csrf")
    try:
        cents = money.parse_money(amount) or 0
        rid = recurring.create(
            user["household_id"], name, cents, cadence, next_due_on, kind=kind,
            category_id=int(category_id) if category_id.isdigit() else None,
            account_id=int(account_id) if account_id.isdigit() else None,
            notes=notes or None,
        )
    except ValueError as exc:
        return redirect(f"/bills/new?error={str(exc).replace(' ', '+')}")
    audit("recurring.created", request, user, recurring=rid)
    return redirect("/bills?saved=1")


@app.get("/bills/{recurring_id}", response_class=HTMLResponse)
def bill_edit_page(request: Request, recurring_id: int):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    rec = recurring.get(hid, recurring_id)
    if rec is None:
        raise HTTPException(status_code=404)
    categories.ensure_taxonomy(hid)
    return render(request, "bill_form.html", rec=rec, kind=rec["kind"],
                  cats=categories.list_categories(hid),
                  accounts=networth.list_accounts(hid),
                  cadences=recurring.CADENCES, today=rec["next_due_on"])


@app.post("/bills/{recurring_id}/update")
def bill_update(request: Request, recurring_id: int, csrf: str = Form(""), name: str = Form(""),
                amount: str = Form(""), cadence: str = Form("monthly"), next_due_on: str = Form(""),
                kind: str = Form("bill"), category_id: str = Form(""), account_id: str = Form(""),
                notes: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect(f"/bills/{recurring_id}")
    try:
        due = db_date(next_due_on)
        recurring.update(
            user["household_id"], recurring_id,
            name=name.strip()[:60], amount_cents=max(1, money.parse_money(amount) or 0),
            cadence=cadence, next_due_on=due, kind=kind,
            category_id=int(category_id) if category_id.isdigit() else None,
            account_id=int(account_id) if account_id.isdigit() else None,
            anchor_day=int(due[8:10]),
            notes=notes or None,
        )
    except ValueError as exc:
        return redirect(f"/bills/{recurring_id}?error={str(exc).replace(' ', '+')}")
    return redirect("/bills?saved=1")


def db_date(value: str) -> str:
    from datetime import date as _date
    try:
        return _date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError("Pick a valid date.") from exc


@app.post("/bills/{recurring_id}/confirm")
def bill_confirm(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.set_status(user["household_id"], recurring_id, "confirmed")
    return redirect("/bills")


@app.post("/bills/{recurring_id}/ignore")
def bill_ignore(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.set_status(user["household_id"], recurring_id, "ignored")
    return redirect("/bills")


@app.post("/bills/{recurring_id}/end")
def bill_end(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.set_status(user["household_id"], recurring_id, "ended")
    return redirect("/bills")


@app.post("/bills/{recurring_id}/delete")
def bill_delete(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.delete(user["household_id"], recurring_id)
    return redirect("/bills")


# ---------------------------------------------------------------- recurring (P4b)
def _recurring_redirect(page: str = "/recurring") -> RedirectResponse:
    return redirect(page)


@app.get("/recurring", response_class=HTMLResponse)
def recurring_page(request: Request, month: str = "", tab: str = "", view: str = ""):
    """Recurring: this month's bills and income, a calendar, and everything tracked.

    `/bills` keeps every route it had. This page reads the same rows and the same
    paid-matching; it adds the month's paid/skipped marks and the review flow.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    key = month if budgets.month_key(month) == month else budgets.month_key()
    tab = tab if tab in ("monthly", "all") else "monthly"
    view = view if view in ("list", "calendar") else "list"
    panel = recview.month_panel(hid, key)
    return render(
        request, "recurring.html",
        panel=panel, tab=tab, view=view,
        all_rows=recview.manage_rows(hid),
        review=recview.review_queue(hid),
        trash_rows=recview.trash(hid),
        cats=categories.list_categories(hid),
        accounts=networth.list_accounts(hid),
        cadences=recurring.CADENCES,
        today=db.local_today().isoformat(),
        saved=request.query_params.get("saved"),
        scanned=request.query_params.get("scanned"),
        undone=request.query_params.get("undone"),
    )


@app.post("/recurring/scan")
def recurring_scan(request: Request, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring?error=csrf")
    added = recurring.scan(user["household_id"])
    audit("recurring.scanned", request, user, added=added)
    return redirect(f"/recurring?scanned={added}&tab=all")


@app.get("/recurring/review", response_class=HTMLResponse)
def recurring_review_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    return render(request, "recurring_review.html", review=recview.review_queue(hid),
                  cadences=recurring.CADENCES, accounts=networth.list_accounts(hid),
                  cats=categories.list_categories(hid))


@app.post("/recurring/review/{recurring_id}")
def recurring_review(request: Request, recurring_id: int, csrf: str = Form(""),
                     action: str = Form("accept"), cadence: str = Form(""),
                     amount: str = Form(""), kind: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring/review?error=csrf")
    hid = user["household_id"]
    row = recurring.get(hid, recurring_id)
    if row is None:
        raise HTTPException(status_code=404)
    fields: dict = {}
    if cadence in recurring.CADENCES:
        fields["cadence"] = cadence
        fields["interval_days"] = recurring.CADENCES[cadence][1]
    if amount.strip():
        cents = money.parse_money(amount) or 0
        if cents > 0:
            fields["amount_cents"] = cents
    if kind in ("bill", "income"):
        fields["kind"] = kind
    if action == "ignore":
        recurring.set_status(hid, recurring_id, "ignored")
        audit("recurring.review_ignored", request, user, recurring=recurring_id)
        return redirect("/recurring/review")
    if action == "edit":
        recurring.update(hid, recurring_id, **fields)
        recurring.set_status(hid, recurring_id, "confirmed")
        audit("recurring.review_edited", request, user, recurring=recurring_id)
        return redirect("/recurring/review")
    recurring.update(hid, recurring_id, **fields)
    recurring.set_status(hid, recurring_id, "confirmed")
    audit("recurring.confirmed", request, user, recurring=recurring_id)
    return redirect("/recurring/review")


@app.get("/recurring/manage", response_class=HTMLResponse)
def recurring_manage_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    return render(request, "recurring_manage.html", rows=recview.manage_rows(hid),
                  trash_rows=recview.trash(hid), accounts=networth.list_accounts(hid),
                  cats=categories.list_categories(hid), cadences=recurring.CADENCES,
                  undone=request.query_params.get("undone"),
                  saved=request.query_params.get("saved"))


@app.post("/recurring/{recurring_id}/pause")
def recurring_pause(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.set_status(user["household_id"], recurring_id, "paused")
        audit("recurring.paused", request, user, recurring=recurring_id)
    return redirect("/recurring/manage?saved=1")


@app.post("/recurring/{recurring_id}/resume")
def recurring_resume(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        recurring.set_status(user["household_id"], recurring_id, "confirmed")
        audit("recurring.resumed", request, user, recurring=recurring_id)
    return redirect("/recurring/manage?saved=1")


@app.post("/recurring/{recurring_id}/skip")
def recurring_skip(request: Request, recurring_id: int, csrf: str = Form(""),
                   due_on: str = Form(""), next: str = Form("/recurring")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring?error=csrf")
    hid = user["household_id"]
    try:
        due = db_date(due_on) if due_on else recview.skip_next(hid, recurring_id)
        if due_on:
            recview.mark(hid, recurring_id, due, "skipped")
    except ValueError as exc:
        return redirect(f"/recurring?error={str(exc).replace(' ', '+')}")
    audit("recurring.skipped", request, user, recurring=recurring_id, due_on=due)
    return redirect(next if next.startswith("/") else "/recurring")


@app.post("/recurring/{recurring_id}/paid")
def recurring_mark_paid(request: Request, recurring_id: int, csrf: str = Form(""),
                        due_on: str = Form(""), next: str = Form("/recurring")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring?error=csrf")
    hid = user["household_id"]
    row = recurring.get(hid, recurring_id)
    if row is None:
        raise HTTPException(status_code=404)
    due = due_on or row["due_on"] or row["next_due_on"]
    recview.mark(hid, recurring_id, due, "paid")
    audit("recurring.marked_paid", request, user, recurring=recurring_id, due_on=due)
    return redirect(next if next.startswith("/") else "/recurring")


@app.post("/recurring/{recurring_id}/unpaid")
def recurring_mark_unpaid(request: Request, recurring_id: int, csrf: str = Form(""),
                          due_on: str = Form(""), next: str = Form("/recurring")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf) and due_on:
        recview.unmark(user["household_id"], recurring_id, db_date(due_on), "paid")
    return redirect(next if next.startswith("/") else "/recurring")


@app.post("/recurring/{recurring_id}/quick")
def recurring_quick(request: Request, recurring_id: int, csrf: str = Form(""),
                    amount: str = Form(""), cadence: str = Form(""), account_id: str = Form(""),
                    category_id: str = Form(""), anchor_day: str = Form("")):
    """Manage recurring's inline edit: amount, cadence, account, category, day of month."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring/manage?error=csrf")
    hid = user["household_id"]
    fields: dict = {}
    if amount.strip():
        cents = money.parse_money(amount) or 0
        if cents <= 0:
            return redirect("/recurring/manage?error=Amount+must+be+above+zero")
        fields["amount_cents"] = cents
    if cadence in recurring.CADENCES:
        fields["cadence"] = cadence
        fields["interval_days"] = recurring.CADENCES[cadence][1]
    if account_id:
        fields["account_id"] = int(account_id) if account_id.isdigit() else None
    if category_id:
        fields["category_id"] = int(category_id) if category_id.isdigit() else None
    if anchor_day.isdigit() and 1 <= int(anchor_day) <= 31:
        fields["anchor_day"] = int(anchor_day)
    try:
        recurring.update(hid, recurring_id, **fields)
    except ValueError as exc:
        return redirect(f"/recurring/manage?error={str(exc).replace(' ', '+')}")
    audit("recurring.edited", request, user, recurring=recurring_id)
    return redirect("/recurring/manage?saved=1")


@app.post("/recurring/{recurring_id}/delete")
def recurring_delete(request: Request, recurring_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/recurring/manage")
    try:
        trash_id = recview.delete_with_undo(user["household_id"], recurring_id)
    except ValueError:
        return redirect("/recurring/manage")
    audit("recurring.deleted", request, user, recurring=recurring_id)
    return redirect(f"/recurring/manage?undo={trash_id}")


@app.post("/recurring/trash/{trash_id}/restore")
def recurring_restore(request: Request, trash_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        try:
            recview.restore(user["household_id"], trash_id)
            audit("recurring.restored", request, user, trash=trash_id)
            return redirect("/recurring/manage?undone=1")
        except ValueError:
            pass
    return redirect("/recurring/manage")


@app.get("/forecast", response_class=HTMLResponse)
def forecast_page(request: Request):
    """Retired in 2.0.2 with /forecasting: one Retirement destination."""
    return RedirectResponse("/retirement", status_code=301)



# ---------------------------------------------------------------- investments
INVESTMENT_TABS = (("holdings", "Holdings"), ("performance", "Performance"),
                   ("allocation", "Allocation"), ("options", "Options desk"),
                   ("bitcoin", "Bitcoin"))


def _investment_tab(value: str | None) -> str:
    value = (value or "").strip().lower()
    return value if value in {key for key, _ in INVESTMENT_TABS} else "holdings"


@app.get("/investments", response_class=HTMLResponse)
def investments_page(request: Request, tab: str = "", group: str = "class",
                     sort: str = "value", direction: str = "desc", period: str = "",
                     bench: str | None = None, range: str = "", holding: str = ""):
    """Investments: holdings, the backtested comparison, allocation, options and bitcoin.

    Every panel is server-rendered and all of them are in the document; `?tab=` decides
    which one is shown. That keeps a link shareable, keeps every existing control
    reachable without JavaScript, and means a test can assert on any panel's content.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    _refresh_btc(hid)
    group = group if group in {key for key, _ in investing.GROUPS} else "class"
    sort = sort if sort in {key for key, _ in investing.SORTS} else "value"
    direction = "asc" if str(direction).lower() == "asc" else "desc"
    period = investing.period_key(period)
    chosen = investing.bench_keys(request.query_params.get("bench"))
    active = _investment_tab(tab)

    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    opts = portfolio.options(hid)
    # Performance keeps its own frame (and its cookie) — it is the same chart the old
    # /performance page drew, now one tab.
    frame = (range or request.cookies.get("perf_range") or "1y").lower()
    if frame not in dict(performance.FRAMES):
        frame = "1y"
    # Cache-only, always. A render must never wait on a quote source: a slow feed turned
    # one page load into a two-minute hang and wedged the browser. `investing.warm` fills
    # the cache in the background and the next load draws the line; until then the card
    # says the closes are on their way instead of inventing a flat series.
    perf_curve = performance.curve(hid, days=performance.frame_days(frame), fetch=False)
    perf_cold = not (market.cached_bars(["^GSPC"]).get("^GSPC") or {})
    view = investing.holdings_view(hid, rows, group=group, sort=sort, direction=direction)
    comparison = investing.comparison(hid, period, chosen, fetch=False, rows_for_day=rows)
    investing.warm(hid, rows)
    drawer = None
    if holding.isdigit():
        wanted = int(holding)
        drawer = next((r for g in view["groups"] for r in g["rows"] if r.get("id") == wanted), None)
        if drawer is None:
            raise HTTPException(status_code=404)
    response = render(
        request, "investments.html",
        acct_tab="investments",
        rows=rows,
        view=view,
        groups=portfolio.group_by_account(rows),
        freshness=portfolio.account_freshness(hid),
        totals=portfolio.totals(rows),
        manual_count=sum(1 for r in rows if r.get("source") != "plaid"),
        by_kind=portfolio.allocation(rows, "kind"),
        allocation=investing.allocation(rows),
        day=investing.day_change(rows),
        comparison=comparison,
        bench_keys=chosen,
        period=period,
        inv_periods=investing.PERIODS,
        group_key=group,
        group_options=investing.GROUPS,
        sort=sort,
        direction=direction,
        sorts=investing.SORTS,
        accounts=portfolio.investment_accounts(hid),
        all_accounts=networth.list_accounts(hid),
        opts=opts,
        opt_summary=portfolio.option_summary(opts),
        # The money-weighted return is only honest when the contribution history covers
        # the cost basis; `flows_cover_cost` is what the card checks before printing it.
        perf=portfolio.performance(hid, rows),
        flows=portfolio.list_flows(hid),
        kinds=portfolio.KINDS,
        today=db.local_now().date().isoformat(),
        perf_curve=perf_curve,
        perf_cold=perf_cold,
        perf_ranges=performance.FRAMES,
        perf_range=frame,
        bitcoin=investing.bitcoin_holdings(hid),
        balance_note=investing.balance_note(hid, rows),
        drawer=drawer,
        active_tab=active,
        inv_tabs=INVESTMENT_TABS,
        saved=request.query_params.get("saved"),
        synced=request.query_params.get("synced"),
    )
    response.set_cookie("perf_range", frame, max_age=60 * 60 * 24 * 365,
                        httponly=True, samesite="lax")
    return response


@app.get("/investments/export.csv")
def investments_export(request: Request, group: str = "class", sort: str = "value",
                       direction: str = "desc"):
    """The holdings table as it stands, for a spreadsheet."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    rows = portfolio.holdings(hid)
    rows += portfolio.account_value_rows(hid, rows)
    view = investing.holdings_view(hid, rows, group=group, sort=sort, direction=direction)
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in investing.csv_rows(rows, view):
        writer.writerow(row)
    writer.writerow([])
    totals = portfolio.totals(rows)
    writer.writerow(["Total value", money.cents_to_decimal(totals["value_cents"])])
    writer.writerow(["Cost basis", money.cents_to_decimal(totals["cost_cents"])])
    writer.writerow(["Unrealised", money.cents_to_decimal(totals["gain_cents"])])
    return StreamingResponse(
        iter([buf.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="banana-stand-holdings.csv"'},
    )


@app.get("/portfolio")
def portfolio_alias(request: Request):
    """`/portfolio` is an alias: every bookmark and POST redirect keeps landing here."""
    query = str(request.url.query or "")
    return redirect("/investments" + (f"?{query}" if query else ""), status=301)


@app.get("/performance")
def performance_alias(request: Request):
    """Performance is a tab of Investments now; the old URL still opens it."""
    parts = {"tab": "performance"}
    if request.query_params.get("range"):
        parts["range"] = request.query_params.get("range")
    return redirect("/investments?" + urlencode(parts), status=301)



@app.post("/portfolio/holdings")
def portfolio_add(request: Request, csrf: str = Form(""), account_id: str = Form(""),
                  symbol: str = Form(""), name: str = Form(""), kind: str = Form("stock"),
                  quantity: str = Form(""), cost_basis: str = Form(""), price: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/portfolio?error=csrf")
    try:
        if not account_id.isdigit():
            raise ValueError("Pick an account.")
        qty = money.parse_shares(quantity)
        if qty is None:
            raise ValueError("Enter a quantity.")
        portfolio.add_holding(
            user["household_id"], int(account_id), symbol, qty,
            money.parse_money(cost_basis) or 0, money.parse_money(price) or 0,
            name=name or None, kind=kind,
        )
    except ValueError as exc:
        return redirect(f"/portfolio?error={str(exc).replace(' ', '+')}")
    audit("holding.added", request, user, symbol=symbol.upper())
    return redirect("/portfolio?saved=1")


@app.post("/portfolio/holdings/save")
async def portfolio_save(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/portfolio?error=csrf")
    hid = user["household_id"]
    errors = []
    for key in form.keys():
        if not key.startswith("qty_"):
            continue
        holding_id = int(key.split("_", 1)[1])
        row = db.query_one("SELECT source FROM holdings WHERE id = ? AND household_id = ?",
                           (holding_id, hid))
        if row is None or row["source"] == "plaid":
            continue  # broker-synced rows are refreshed, never edited
        qty_raw = str(form.get(key) or "").strip()
        price_raw = str(form.get(f"price_{holding_id}") or "").strip()
        try:
            # Empty leaves the value alone; a pasted "nan" or "inf" is a form error,
            # never a 500 from a NOT NULL constraint.
            qty = money.parse_shares(qty_raw)
            price = money.parse_money(price_raw) if price_raw else None
        except ValueError as exc:
            errors.append(str(exc))
            continue
        try:
            portfolio.update_holding(hid, holding_id, quantity=qty, price_cents=price)
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        return redirect(f"/portfolio?error={errors[0].replace(' ', '+')}")
    return redirect("/portfolio?saved=1")


@app.post("/portfolio/holdings/{holding_id}/delete")
def portfolio_delete(request: Request, holding_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        portfolio.delete_holding(user["household_id"], holding_id)
    return redirect("/portfolio")


@app.get("/api/symbols")
def api_symbols(request: Request, q: str = ""):
    """Ticker suggestions for the Add Holding form (session required)."""
    user = _require_or_redirect(request)
    if user is None:
        raise HTTPException(status_code=401)
    return {"rows": quotes.search(q)}


@app.get("/api/quote")
def api_quote(request: Request, symbol: str = ""):
    """Name and latest sale price for one ticker (session required)."""
    user = _require_or_redirect(request)
    if user is None:
        raise HTTPException(status_code=401)
    return {"quote": quotes.quote(symbol)}



@app.post("/portfolio/flows")
def portfolio_flow(request: Request, csrf: str = Form(""), occurred_on: str = Form(""),
                   amount: str = Form(""), note: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/portfolio?error=csrf")
    try:
        cents = money.parse_money(amount) or 0
        portfolio.add_flow(user["household_id"], db_date(occurred_on), cents, note=note or None)
    except ValueError as exc:
        return redirect(f"/portfolio?error={str(exc).replace(' ', '+')}")
    return redirect("/portfolio?saved=1")


@app.post("/portfolio/flows/{flow_id}/delete")
def portfolio_flow_delete(request: Request, flow_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        portfolio.delete_flow(user["household_id"], flow_id)
    return redirect("/portfolio")


@app.post("/portfolio/options")
def portfolio_option_add(request: Request, csrf: str = Form(""), underlying: str = Form(""),
                         option_type: str = Form("put"), strike: str = Form(""),
                         expiry_on: str = Form(""), contracts: str = Form("1"),
                         premium: str = Form(""), opened_on: str = Form(""), account_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/portfolio?error=csrf")
    try:
        portfolio.add_option(
            user["household_id"], underlying, option_type,
            money.parse_money(strike) or 0, db_date(expiry_on),
            int(contracts or 1), money.parse_money(premium) or 0, db_date(opened_on),
            account_id=int(account_id) if account_id.isdigit() else None,
        )
    except ValueError as exc:
        return redirect(f"/portfolio?error={str(exc).replace(' ', '+')}")
    return redirect("/portfolio?saved=1")


@app.post("/portfolio/options/{option_id}/close")
def portfolio_option_close(request: Request, option_id: int, csrf: str = Form(""),
                           close_price: str = Form("0"), status: str = Form("closed")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        portfolio.close_option(user["household_id"], option_id,
                               money.parse_money(close_price) or 0, status)
    return redirect("/portfolio")



# ---------------------------------------------------------------- reports
@app.get("/retirement", response_class=HTMLResponse)
def retirement_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    plan = retirement.load_plan(hid)
    # First visit only: seed from the books. Never re-seed a saved plan — "0" is a
    # real answer, and a falsy check here used to overwrite a deliberately blank salary.
    if not alerts.get_setting(hid, retirement.PLAN_KEY):
        plan["spending"] = round(retirement.default_spending(hid) / 100, 2)
        plan["income"][0]["gross"] = round(retirement.default_gross(hid) / 100, 2)
        plan["people"][0]["name"] = plan["people"][0]["name"] or user["display_name"]
    # The timeline's slider is a VIEW of the same engine: it never saves a plan. The
    # baseline run and the with-events run therefore both start from the same view, so
    # the two lines differ only by the events.
    try:
        view_age = int(request.query_params.get("retire_age") or 0) or None
        view_end = int(request.query_params.get("end_age") or 0) or None
    except ValueError:
        view_age = view_end = None
    view_plan = forecasting.apply_view(plan, view_age, view_end)
    result = retirement.project(hid, view_plan)
    try:
        runs = max(200, min(int(request.query_params.get("runs") or 1000), 20000))
    except ValueError:
        runs = 1000
    mc = retirement.cached_monte_carlo(hid, plan, runs=runs) if result.get("ready") else None
    earliest = retirement.earliest_retirement(hid, plan) if result.get("ready") else None
    rows = retirement.plan_accounts(hid, plan)
    # Property and 529 savings sit in net worth but never fund ordinary withdrawals —
    # say so on the page, or their absence reads as a bug.
    held_ids = {a["id"] for a in rows}
    outside = [a for a in networth.list_accounts(hid)
               if a["id"] not in held_ids and not a.get("is_liability")
               and (a.get("type") or "") in ("real_estate", "other_asset", "529")
               and int(a.get("current_balance_cents") or 0) > 0]
    return render(request, "retirement.html", plan=plan, result=result, mc=mc, earliest=earliest,
                  account_rows=rows,
                  excluded_equity=sum(int(a["current_balance_cents"]) for a in outside),
                  excluded_equity_names=[a["name"] for a in outside])


@app.get("/forecasting", response_class=HTMLResponse)
def forecasting_page(request: Request):
    """Retired in 2.0.2: Retirement is the one destination for the plan."""
    return RedirectResponse("/retirement", status_code=301)


@app.post("/retirement/save")
async def retirement_save(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/retirement?error=csrf")
    hid = user["household_id"]

    def num(name: str, default: float = 0.0) -> float:
        raw = str(form.get(name) or "").replace(",", "").replace("$", "").strip()
        try:
            value = float(raw) if raw else default
        except ValueError:
            return default
        # "nan" and "inf" parse fine and would poison every downstream comparison.
        return value if math.isfinite(value) else default

    def whole(name: str, default: int = 0) -> int:
        return int(round(num(name, default)))

    plan = retirement.load_plan(hid)
    own_account_ids = {a["id"] for a in networth.list_accounts(hid)}
    for i in (0, 1):
        person = plan["people"][i]
        person["name"] = str(form.get(f"p{i + 1}_name") or "").strip()[:40]
        person["birth_year"] = whole(f"p{i + 1}_birth_year", 0) or None
        person["retire_age"] = whole(f"p{i + 1}_retire_age", 65) or 65
        income = plan["income"][i]
        income["gross"] = num(f"gross{i + 1}")
        freq = str(form.get(f"freq{i + 1}") or "annual")
        income["frequency"] = freq if freq in retirement.PERIODS_PER_YEAR else "annual"
        income["raise_pct"] = num(f"raise_{i + 1}")
        income["savings_monthly"] = num(f"savings_{i + 1}")
        target = str(form.get(f"savings_acct_{i + 1}") or "").strip()
        income["savings_account_id"] = (
            int(target) if target.isdigit() and int(target) in own_account_ids else None)
        income["k401_pct"] = num(f"k401_{i + 1}")
        income["match_pct"] = num(f"match_{i + 1}")
        income["match_up_to_pct"] = num(f"match_cap_{i + 1}")
        plan["ss"][i]["pia"] = num(f"ss_pia{i + 1}")
        plan["ss"][i]["claim_age"] = whole(f"ss_claim{i + 1}", 67) or 67
    plan["spending"] = num("spending")
    plan["return_pct"] = num("return_pct", 6.0)
    plan["return_volatility_pct"] = num("return_volatility_pct", 15.0)
    plan["inflation_pct"] = num("inflation_pct", 3.0)
    plan["state_tax_pct"] = num("state_tax_pct", 5.75)
    plan["max_age"] = whole("max_age", 95) or 95
    plan["taxable_basis_pct"] = num("taxable_basis_pct", 70)
    plan["roth_conversion"] = num("roth_conversion")
    crypto_raw = str(form.get("crypto_return_pct") or "").strip()
    plan["crypto_return_pct"] = num("crypto_return_pct") if crypto_raw else None

    # Timed spending rows are addressed by index so an unchecked "inflates" box
    # cannot shift the others out of line. Blank rows are dropped, not saved as zeros.
    adjustments = []
    for idx in range(24):
        name = str(form.get(f"adj_name_{idx}") or "").strip()
        annual = num(f"adj_amount_{idx}")
        if not name and annual == 0:
            continue   # negatives are legitimate: a bill that stops
        adjustments.append({
            "name": name[:40] or "Adjustment",
            "annual": annual,
            "start_year": whole(f"adj_start_{idx}", 0) or None,
            "end_year": whole(f"adj_end_{idx}", 0) or None,
            "inflates": bool(str(form.get(f"adj_inflates_{idx}") or "").strip()),
        })
    plan["adjustments"] = adjustments

    # One basis override per taxable account, if the user typed one.
    basis = {}
    for key, value in form.items():
        if key.startswith("basis_acct_") and str(value).strip():
            try:
                basis[key.replace("basis_acct_", "")] = float(str(value).replace(",", "").replace("$", ""))
            except ValueError:
                continue
    plan["basis_by_account"] = basis

    plan["pension"]["monthly"] = num("pension_monthly")
    plan["pension"]["start_age"] = whole("pension_start", 65) or 65
    retirement.save_plan(hid, plan)
    audit("retirement.saved", request, user)
    return redirect("/retirement")


# ---------------------------------------------------------------- forecasting (P4b)
def _event_fields(form) -> dict:
    def num(key: str, default: float = 0.0) -> float:
        raw = str(form.get(key) or "").replace(",", "").replace("$", "").strip()
        try:
            value = float(raw) if raw else default
        except ValueError:
            return default
        return value if math.isfinite(value) else default

    def whole(key: str, default: int = 0) -> int:
        return int(round(num(key, default)))

    def cents(key: str) -> int:
        return max(0, int(round(num(key) * 100)))

    end = str(form.get("end_year") or "").strip()
    age = str(form.get("age") or "").strip()
    return {
        "name": str(form.get("name") or "").strip()[:60] or None,
        "amount_cents": cents("amount"),
        "extra_cents": cents("down_payment"),
        "rate_pct": num("rate_pct"),
        "term_months": max(1, min(whole("term_years", 30) * 12, 600)),
        "start_year": whole("start_year", db.local_today().year),
        "end_year": whole("end_year") if end.isdigit() else None,
        "age": whole("age") if age.isdigit() else None,
        "notes": str(form.get("notes") or "").strip()[:200] or None,
    }


@app.post("/forecasting/events")
async def forecasting_event_create(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/forecasting?error=csrf#events")
    fields = _event_fields(form)
    try:
        forecasting.create(user["household_id"], str(form.get("kind") or "expense"),
                           fields["name"] or "Event", fields["amount_cents"], fields["extra_cents"],
                           fields["rate_pct"], fields["term_months"], fields["start_year"],
                           fields["end_year"], fields["age"], fields["notes"])
        audit("forecasting.event_added", request, user)
    except ValueError as exc:
        return redirect(f"/forecasting?error={str(exc).replace(' ', '+')}#events")
    return redirect("/forecasting?saved=1#events")


@app.post("/forecasting/events/{event_id}")
async def forecasting_event_update(request: Request, event_id: int):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/forecasting?error=csrf#events")
    hid = user["household_id"]
    if forecasting.get(hid, event_id) is None:
        raise HTTPException(status_code=404)
    fields = _event_fields(form)
    if fields["name"] is None:
        fields.pop("name")
    forecasting.update(hid, event_id, **fields)
    audit("forecasting.event_edited", request, user, event=event_id)
    return redirect("/forecasting?saved=1#events")


@app.post("/forecasting/events/{event_id}/toggle")
def forecasting_event_toggle(request: Request, event_id: int, csrf: str = Form(""),
                             enabled: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        forecasting.set_enabled(user["household_id"], event_id, bool(enabled))
    return redirect("/forecasting#events")


@app.post("/forecasting/events/{event_id}/move")
def forecasting_event_move(request: Request, event_id: int, csrf: str = Form(""),
                           start_year: str = Form("")):
    """A dragged marker writes one year; fetch gets JSON back, a plain post redirects."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "csrf"}, status_code=403)
    try:
        forecasting.move(user["household_id"], event_id, int(start_year))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    audit("forecasting.event_moved", request, user, event=event_id, year=start_year)
    if request.headers.get("x-requested-with", "").lower() == "fetch":
        return JSONResponse({"ok": True, "start_year": int(start_year)})
    return redirect("/forecasting#events")


@app.post("/forecasting/events/{event_id}/delete")
def forecasting_event_delete(request: Request, event_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        forecasting.delete(user["household_id"], event_id)
    return redirect("/forecasting")


@app.get("/api/forecasting/projection")
def api_forecasting_projection(request: Request, retire_age: str = "", end_age: str = ""):
    """The debounced slider endpoint: same engine, scenario view, nothing saved."""
    user = _require_or_redirect(request)
    if user is None:
        return JSONResponse({"ok": False, "error": "sign in"}, status_code=401)
    hid = user["household_id"]
    plan = retirement.load_plan(hid)

    def whole(value: str) -> int | None:
        return int(value) if value.strip().isdigit() else None

    age, end = whole(retire_age), whole(end_age)
    view = forecasting.apply_view(plan, age, end)
    base = retirement.project(hid, view)
    tl = forecasting.timeline(hid, plan, base, retire_age=age, end_age=end)
    return JSONResponse({
        "ok": True,
        "ready": bool(tl.get("ready")),
        "reason": tl.get("reason"),
        "labels": tl.get("labels") or [],
        "ages": tl.get("ages") or [],
        "baseline_points": tl.get("baseline_points") or "",
        "events_points": tl.get("events_points") or "",
        "baseline_series": tl.get("baseline_series") or [],
        "events_series": tl.get("events_series") or [],
        "with_events": bool(tl.get("with_events")),
        "retire_pct": tl.get("retire_pct"),
        "baseline_at_retirement_cents": tl.get("baseline_at_retirement_cents"),
        "with_events_at_retirement_cents": tl.get("with_events_at_retirement_cents"),
        "baseline_final_cents": tl.get("baseline_final_cents"),
        "with_events_final_cents": tl.get("with_events_final_cents"),
        "baseline_succeeds": tl.get("baseline_succeeds"),
        "with_events_succeeds": tl.get("with_events_succeeds"),
    })


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, month: str = "", viz: str = "", group: str = "",
                 flow: str = "", tab: str = "", range: str = "", from_: str = "",
                 to: str = "", compare: str = "", sankey: str = ""):
    """The report workspace: cash flow (Sankey), spending and income.

    Every pre-P3 query string still lands on the same screen: `?month=` opens that month,
    `?group=`/`?viz=` still choose the dimension and the view, and `?flow=income` still
    selects the income side. `?from=cash-flow` (the P1 placeholder's URL) redirects to the
    real Cash Flow page rather than rendering a second cash-flow view.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if str(request.query_params.get("from") or "") == "cash-flow":
        keep = {k: v for k, v in request.query_params.items()
                if k in {"granularity", "year", "period", "account_id", "owner", "tags"}}
        return redirect("/cash-flow" + (("?" + urlencode(keep)) if keep else ""), status=302)
    hid = user["household_id"]
    params = {key: str(value) for key, value in request.query_params.items()}
    if "from" in params and "from_" not in params:
        # FastAPI's `from_` alias: the raw query is what the resolver reads.
        params["from"] = str(request.query_params.get("from") or "")
    view = reports.view_rows(hid, params)
    view["query"] = request.url.query
    view["filter_options"] = cashflow.filter_options(hid)
    view["dimensions"] = [{"key": k, "label": v, "active": k == view["dimension"]}
                          for k, v in cashflow.DIMENSIONS]
    return render(request, "reports.html", r=view, **view)


@app.get("/reports/chart.svg")
def reports_chart_svg(request: Request, month: str = "", range: str = "", from_: str = "",
                      to: str = "", group: str = "", sankey: str = ""):
    """The Sankey as a downloadable file — server-rendered, no client rasterising."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    params = dict(request.query_params)
    data = reports.view_rows(user["household_id"], params)
    svg = reports.sankey_svg(data["sankey"], title=f"Cash flow · {data['range']['label']}")
    return Response(
        content=svg.encode("utf-8"),
        media_type="image/svg+xml",
        headers={"Content-Disposition": 'attachment; filename="banana-stand-cash-flow.svg"',
                 "X-Content-Type-Options": "nosniff"},
    )


@app.get("/reports/view.csv")
def reports_view_csv(request: Request):
    """The current view as CSV: the rows on screen, then the report's own totals."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    data = reports.view_rows(hid, dict(request.query_params))
    dimension = data["dimension"]
    side = data["side"]

    def _safe(value) -> str:
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([data["dimension_label"], f"{side.title()} ({data['range']['label']})",
                     "Share %", f"{data['range']['prev_label']}", "Change"])
    for row in data["rows"]["rows"]:
        writer.writerow([_safe(row["name"]), money.cents_to_decimal(row["cents"]),
                         f"{row['share_pct']:.1f}",
                         money.cents_to_decimal(row["before_cents"]),
                         money.cents_to_decimal(row["compare"]["delta_cents"])])
    writer.writerow([])
    writer.writerow(["Total income", money.cents_to_decimal(data["totals"]["income_cents"])])
    writer.writerow(["Total expenses", money.cents_to_decimal(data["totals"]["expense_cents"])])
    writer.writerow(["Net income", money.cents_to_decimal(data["totals"]["net_cents"])])
    rate = data["totals"]["savings_rate"]
    writer.writerow(["Savings rate", "" if rate is None else f"{rate:.1f}%"])
    audit("report.view_exported", request, user, tab=data["tab"], dimension=dimension,
          start=data["range"]["start"], end=data["range"]["end"])
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="banana-stand-{data["tab"]}-{data["range"]["start"]}.csv"'},
    )


@app.post("/reports/save")
def reports_save(request: Request, csrf: str = Form(""), name: str = Form(""),
                 query: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/reports?error=csrf")
    try:
        report_id = reports.save_report(user["household_id"], name, query, user["id"])
    except ValueError:
        return redirect("/reports?error=name")
    audit("report.saved", request, user, report=report_id)
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": report_id, "name": name.strip()[:60]})
    return redirect(f"/reports?{query}&saved={report_id}" if query else f"/reports?saved={report_id}")


@app.post("/reports/{report_id}/rename")
def reports_rename(request: Request, report_id: int, csrf: str = Form(""),
                   name: str = Form(""), query: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/reports?error=csrf")
    try:
        reports.rename_report(user["household_id"], report_id, name)
    except ValueError:
        return redirect("/reports?error=name")
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": report_id, "name": name.strip()[:60]})
    return redirect(f"/reports?{query}" if query else "/reports")


@app.post("/reports/{report_id}/delete")
def reports_delete(request: Request, report_id: int, csrf: str = Form(""), query: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/reports?error=csrf")
    reports.delete_report(user["household_id"], report_id)
    audit("report.deleted", request, user, report=report_id)
    if _wants_json(request):
        return JSONResponse({"ok": True, "id": report_id})
    return redirect(f"/reports?{query}" if query else "/reports")


@app.get("/reports/export.csv")
def reports_export(request: Request, month: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    # A hand-typed month must fall back, never raise in month_bounds.
    month = budgets.month_key(month)
    start, end = reports._month_bounds(month)
    rows = reports.export_rows(hid, start, end)
    import csv as _csv
    import io as _io

    def _safe(value) -> str:
        """A cell that starts with = + - @ is a formula in a spreadsheet. Neutralise text cells."""
        text = "" if value is None else str(value)
        return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text

    income = sum(r["amount_cents"] for r in rows if r["kind"] == "income")
    expense = -sum(r["amount_cents"] for r in rows if r["kind"] != "income")
    net = income - expense

    buf = _io.StringIO()
    writer = _csv.writer(buf)
    # Both provider dates travel: `Date` is the effective date every page buckets by,
    # `Posted` is the bank's settlement date a statement is filed under, and
    # `Authorized` is empty for a manual row or a CSV import.
    writer.writerow(["Date", "Merchant", "Amount", "Category", "Account", "Notes", "Type", "Split",
                     "Posted", "Authorized"])
    for row in rows:
        writer.writerow([row["effective_on"], _safe(row["merchant"]),
                         money.cents_to_decimal(row["amount_cents"]),
                         _safe(row["category"]), _safe(row["account"]), _safe(row["notes"]),
                         "Income" if row["kind"] == "income" else "Expense",
                         "split" if row["is_split"] else "",
                         row["posted_on"], row["authorized_on"] or ""])
    # The file states its own totals, so a spreadsheet and the Reports page can be
    # compared directly instead of guessed at. The last row is the report's Net.
    writer.writerow([])
    writer.writerow(["Income", "", money.cents_to_decimal(income), "", "", "", "", ""])
    writer.writerow(["Expenses", "", money.cents_to_decimal(-expense), "", "", "", "", ""])
    writer.writerow(["Totals", "", money.cents_to_decimal(net), "", "", "", "", ""])
    audit("report.exported", request, user, month=month, rows=len(rows))
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="banana-stand-{month}.csv"'},
    )


# ---------------------------------------------------------------- goals
@app.get("/goals", response_class=HTMLResponse)
def goals_page(request: Request, tab: str = "", manage: str = "", goal: str = "",
               template: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    tab = tab if tab in ("save", "debt") else "save"
    open_goal = None
    if goal.isdigit():
        row = db.query_one("SELECT * FROM goals WHERE household_id = ? AND id = ?", (hid, int(goal)))
        if row:
            open_goal = goals.card(hid, dict(row))
    return render(
        request, "goals.html",
        tab=tab,
        cards=goals.cards(hid, "save"),
        debt_cards=goals.cards(hid, "debt"),
        goal_list=goals.list_goals(hid),
        accounts=networth.list_accounts(hid),
        options=goals.allocation_options(hid),
        emojis=goals.EMOJIS,
        open_goal=open_goal,
        activity=goals.activity(hid, open_goal["id"]) if open_goal else [],
        show_manage=bool(manage),
        template_name={"emergency": "Emergency fund", "vacation": "Vacation"}.get(template, ""),
        saved=request.query_params.get("saved"),
        today=db.local_now().date().isoformat(),
    )


@app.get("/goals/manage", response_class=HTMLResponse)
def goals_manage_page(request: Request):
    return redirect("/goals?manage=1")


@app.post("/goals")
def goal_create(request: Request, csrf: str = Form(""), name: str = Form(""),
                target: str = Form(""), target_date: str = Form(""),
                account_id: str = Form(""), notes: str = Form(""),
                kind: str = Form("save"), emoji: str = Form(""), monthly: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/goals?error=csrf")
    hid = user["household_id"]
    kind = kind if kind in ("save", "debt") else "save"
    acct = None
    start_cents = 0
    if account_id.isdigit():
        acct = db.query_one("SELECT * FROM accounts WHERE household_id = ? AND id = ?",
                            (hid, int(account_id)))
    try:
        cents = money.parse_money(target) or 0
        if kind == "debt":
            # A pay-down goal's target is the balance it started from; the household can
            # still type a smaller target (pay off half the card) and the card shows both.
            balance = abs(int(acct["current_balance_cents"] or 0)) if acct else 0
            start_cents = cents or balance
            cents = cents or balance
            if not cents:
                raise ValueError("Pick the liability account this goal pays down.")
        goals.create(hid, name, cents, target_date or None,
                     int(account_id) if account_id.isdigit() else None, notes or None,
                     kind=kind, emoji=emoji, monthly_cents=money.parse_money(monthly) or 0,
                     start_cents=start_cents)
    except ValueError as exc:
        return redirect(f"/goals?error={str(exc).replace(' ', '+')}")
    return redirect(f"/goals?saved=1&tab={kind}")


@app.post("/goals/{goal_id}/contribute")
def goal_contribute(request: Request, goal_id: int, csrf: str = Form(""), amount: str = Form(""),
                    occurred_on: str = Form(""), note: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/goals?error=csrf")
    try:
        goals.contribute(user["household_id"], goal_id, money.parse_money(amount) or 0,
                         occurred_on or None, note or None)
    except ValueError as exc:
        return redirect(f"/goals?error={str(exc).replace(' ', '+')}")
    return redirect("/goals?saved=1")


@app.post("/goals/{goal_id}/allocate")
def goal_allocate(request: Request, goal_id: int, csrf: str = Form(""), account_id: str = Form(""),
                  amount: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/goals?error=csrf")
    if not account_id.isdigit():
        return redirect("/goals?error=Pick+an+account")
    try:
        goals.allocate(user["household_id"], goal_id, int(account_id),
                       money.parse_money(amount) or 0)
        audit("goal.allocated", request, user, goal=goal_id)
    except ValueError as exc:
        return redirect(f"/goals?error={str(exc).replace(' ', '+')}")
    return redirect(f"/goals?goal={goal_id}&saved=1")


@app.post("/goals/allocations/{allocation_id}/release")
def goal_release(request: Request, allocation_id: int, csrf: str = Form(""), goal_id: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        goals.release(user["household_id"], allocation_id)
        audit("goal.released", request, user, allocation=allocation_id)
    return redirect(f"/goals?goal={goal_id}&saved=1" if goal_id.isdigit() else "/goals?saved=1")


@app.post("/goals/{goal_id}/update")
def goal_update(request: Request, goal_id: int, csrf: str = Form(""), name: str = Form(""),
                target: str = Form(""), target_date: str = Form(""), status: str = Form(""),
                emoji: str = Form(""), monthly: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/goals?error=csrf")
    fields: dict = {}
    if name:
        fields["name"] = name.strip()[:60]
    if target:
        fields["target_cents"] = money.parse_money(target) or 0
    if target_date:
        fields["target_date"] = target_date
    if status in ("active", "achieved", "paused"):
        fields["status"] = status
    if emoji:
        fields["emoji"] = emoji[:8]
    if monthly.strip():
        fields["monthly_cents"] = money.parse_money(monthly) or 0
    goals.update(user["household_id"], goal_id, **fields)
    return redirect("/goals?saved=1")


@app.post("/goals/{goal_id}/delete")
def goal_delete(request: Request, goal_id: int, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if csrf_ok(request, csrf):
        goals.delete(user["household_id"], goal_id)
    return redirect("/goals")


# ---------------------------------------------------------------- release notes
@app.get("/whats-new", response_class=HTMLResponse)
def whats_new_page(request: Request):
    """The 2.0 release notes, linked from Settings › About and the bell once.

    Opening the page is the read receipt that retires the bell's one-time note. It
    writes one settings row and nothing else; the page is behind the session gate, so
    this cannot be triggered by a crawler.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    try:
        alerts.set_setting(user["household_id"], "whats_new_seen", config.WHATS_NEW_KEY)
    except Exception:  # a read receipt must never take the page down
        logger.warning("whats-new receipt failed", exc_info=True)
    return render(request, "whats_new.html")


# ---------------------------------------------------------------- alerts
@app.get("/alerts", response_class=HTMLResponse)
def alerts_page(request: Request):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    items = alerts.evaluate(hid)
    return render(request, "alerts.html", items=items, counts=alerts.counts(items),
                  settings={k: alerts.get_setting(hid, k) for k in alerts.DEFAULT_SETTINGS},
                  saved=request.query_params.get("saved"))


@app.post("/alerts/dismiss")
def alerts_dismiss(request: Request, csrf: str = Form(""), key: str = Form(""),
                   clear_all: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/alerts?error=csrf")
    hid = user["household_id"]
    if clear_all:
        alerts.dismiss(hid, [a["key"] for a in alerts.evaluate(hid, include_dismissed=True)])
    elif key:
        alerts.dismiss(hid, [key])
    return redirect("/alerts")


@app.post("/alerts/settings")
def alerts_settings(request: Request, csrf: str = Form(""), large_txn: str = Form(""),
                    bill_days: str = Form(""), forecast_days: str = Form(""),
                    next: str = Form(""), notify_form: str = Form(""),
                    account_disconnected: str = Form(""), deposit: str = Form(""),
                    deposit_min: str = Form(""), expense: str = Form(""),
                    expense_min: str = Form(""), needs_review: str = Form(""),
                    bill_due: str = Form(""), over_budget: str = Form(""),
                    large_txn_alert: str = Form("")):
    """Alert thresholds. Shared by /alerts and Settings → Notifications.

    `notify_form=1` marks the Settings page's form. Without it the toggles are not
    written: every older caller posts only the three numeric fields, and an absent
    checkbox would otherwise switch all seven streams off.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired. Try again."}, status_code=400)
        return redirect("/alerts?error=csrf")
    hid = user["household_id"]
    if large_txn:
        try:
            alerts.set_setting(hid, "alert_large_txn_cents",
                               max(0, money.parse_money(large_txn) or 50000))
        except (TypeError, ValueError):
            if _wants_json(request):
                return JSONResponse({"ok": False, "error": "That amount is not a number."},
                                    status_code=400)
    if bill_days.isdigit():
        alerts.set_setting(hid, "alert_low_days", max(1, min(30, int(bill_days))))
    if forecast_days.isdigit():
        alerts.set_setting(hid, "alert_forecast_days", max(7, min(180, int(forecast_days))))
    if notify_form:
        values: dict[str, Any] = {
            "account_disconnected": account_disconnected,
            "deposit": deposit,
            "expense": expense,
            "needs_review": needs_review,
            "bill_due": bill_due,
            "over_budget": over_budget,
            "large_txn": large_txn_alert,
        }
        for field, key in (("deposit_min", "deposit_min_cents"),
                           ("expense_min", "expense_min_cents")):
            raw = (deposit_min if field == "deposit_min" else expense_min).strip()
            if raw:
                try:
                    values[key] = int(round(money.parse_money(raw) or 0))
                except (TypeError, ValueError):
                    continue
        notify.save(hid, values)
    if _wants_json(request):
        return JSONResponse({"ok": True, "message": "Notification settings saved."})
    if next.startswith("/settings"):
        return redirect(f"{safe_next(next, '/settings/notifications')}?saved=notifications")
    return redirect("/alerts?saved=1")


@app.post("/settings/household")
def settings_household(request: Request, csrf: str = Form(""), household: str = Form(""),
                       buffer: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.")
    hid = user["household_id"]
    name = (household or "").strip()[:80]
    current = db.query_one("SELECT name, buffer_cents FROM households WHERE id = ?", (hid,))
    cents = current["buffer_cents"]
    if buffer.strip():
        try:
            cents = max(0, money.parse_money(buffer) or 0)
        except ValueError:
            return _save_error(request, "That buffer is not a number.")
    if name:
        db.execute("UPDATE households SET name = ?, buffer_cents = ? WHERE id = ?", (name, cents, hid))
    else:
        db.execute("UPDATE households SET buffer_cents = ? WHERE id = ?", (cents, hid))
    audit("household.updated", request, user, buffer_cents=cents)
    return _saved(request, "household", "Household saved.")


@app.get("/settings/audit", response_class=HTMLResponse)
def audit_page(request: Request, action: str = ""):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    sql = "SELECT * FROM audit_log WHERE household_id = ?"
    args: list = [hid]
    if action:
        sql += " AND action = ?"
        args.append(action)
    sql += " ORDER BY id DESC LIMIT 200"
    rows = [dict(r) for r in db.query_all(sql, tuple(args))]
    actions = [r["action"] for r in db.query_all(
        "SELECT DISTINCT action FROM audit_log WHERE household_id = ? ORDER BY action", (hid,))]
    return render(request, "audit.html", rows=rows, actions=actions, action=action,
                  total=db.query_one("SELECT COUNT(*) AS n FROM audit_log WHERE household_id = ?",
                                     (hid,))["n"])


# ---------------------------------------------------------------- 2.0 shell routes
# The frame's own surface: old URLs, the command palette, notification reads and the
# per-user preferences the sidebar/theme/privacy write. Nothing here touches money.

@app.get("/dashboard")
def legacy_dashboard():
    return redirect("/", status=302)


@app.get("/networth")
def legacy_networth(request: Request):
    """The pre-2.0 net-worth address; the hero moved to Accounts and the page kept."""
    query = str(request.url.query or "")
    return redirect("/net-worth" + (f"?{query}" if query else ""), status=301)


@app.get("/cashflow")
def legacy_cashflow(request: Request):
    """The no-hyphen spelling people type and older links carry."""
    query = str(request.url.query or "")
    return redirect("/cash-flow" + (f"?{query}" if query else ""), status=301)


@app.post("/dashboard/layout")
async def dashboard_layout_save(request: Request, csrf: str = Form(""), layout: str = Form("")):
    """Save the card grid: order, size and hidden flag, one row per user.

    The browser sends the whole arrangement as JSON in one form field; the server
    validates every key against the registry, so a hand-written payload cannot inject a
    card or a size the CSS does not know.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return JSONResponse({"ok": False, "error": "Session expired. Reload the page."},
                            status_code=400)
    try:
        items = json.loads(layout or "[]")
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "That layout is not readable."}, status_code=400)
    if not isinstance(items, list):
        return JSONResponse({"ok": False, "error": "That layout is not readable."}, status_code=400)
    saved = dashboard.save_layout(user["id"], items, config.EDITION)
    return JSONResponse({"ok": True, "layout": saved})


@app.post("/dashboard/layout/reset")
def dashboard_layout_reset(request: Request, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/?error=csrf")
    dashboard.reset_layout(user["id"], config.EDITION)
    return redirect("/?reset=1")


@app.post("/settings/dashboard/cards")
async def settings_dashboard_cards(request: Request, csrf: str = Form(""),
                                   show: list[str] = Form([])):
    """Card gallery in Settings: ticked cards visible, unticked hidden, order kept."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/dashboard?error=csrf")
    shown = {key for key in show if key}
    layout = dashboard.load_layout(user["id"], config.EDITION)
    items = [{"key": row["key"], "size": row["size"],
              "hidden": 0 if row["key"] in shown else 1} for row in layout]
    dashboard.save_layout(user["id"], items, config.EDITION)
    return _saved(request, "dashboard", "Card visibility saved.")


@app.post("/settings/dashboard/reset")
def settings_dashboard_reset(request: Request, csrf: str = Form("")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return redirect("/settings/dashboard?error=csrf")
    dashboard.reset_layout(user["id"], config.EDITION)
    return _saved(request, "dashboard", "Layout reset to the default.")


@app.post("/dashboard/tray")
def dashboard_tray(request: Request, csrf: str = Form(""), key: str = Form(""),
                   action: str = Form("dismiss"), signature: str = Form(""),
                   days: str = Form("7"), next: str = Form("/")):
    """Dismiss or snooze one needs-attention item. Stored per user, in the DB."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired. Reload the page."},
                                status_code=400)
        return redirect("/?error=csrf")
    if not key or not re.fullmatch(r"[a-z_]{2,40}", key):
        return JSONResponse({"ok": False, "error": "Unknown item."}, status_code=400)
    try:
        day_count = int(days or 7)
    except ValueError:
        day_count = 7
    dashboard.set_tray_state(user["id"], key, action, signature[:24], day_count)
    if _wants_json(request):
        return JSONResponse({"ok": True})
    return redirect(safe_next(next, "/") + "#tray")


@app.get("/recurring/classic")
def legacy_recurring():
    """The pre-2.0 Bills & Income screen is still served at `/bills`."""
    return redirect("/bills", status=302)


@app.get("/cash-flow", response_class=HTMLResponse)
def cash_flow_page(request: Request, granularity: str = "", year: str = "", period: str = "",
                   dimension: str = "", side: str = "", share: str = ""):
    """Cash Flow: the bar chart, the selected period's tiles and its two breakdowns.

    `/cash-flow?...` accepts the filters the ledger understands (`account_id`, `owner`,
    `tags`) plus its own view state, so a cash-flow view is a shareable URL.
    """
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    hid = user["household_id"]
    categories.ensure_taxonomy(hid)
    filters = cashflow.filters_from(request.query_params)
    data = cashflow.series(hid, granularity, year or None, period, filters)
    dims = [{"key": k, "label": v, "active": k == cashflow.normalize_dimension(dimension)}
            for k, v in cashflow.DIMENSIONS]
    chosen_dim = cashflow.normalize_dimension(dimension)
    breakdowns = cashflow.breakdown_pair(hid, data["start"], data["end"], chosen_dim, filters)
    share_on = str(share or "") in {"1", "on", "true"}
    for side_key in ("income", "expense"):
        block = breakdowns[side_key]
        block["rows"] = [dict(r, display_cents=(r["share_pct"] if share_on else r["cents"]))
                         for r in block["rows"]]
    # The breakdown links carry the current view forward. Built here rather than in the
    # template because a Jinja macro cannot see a variable set inside the block that
    # calls it — the links came out empty and every tab reset the view.
    base_qs = ("/cash-flow?" + urlencode({"granularity": data["granularity"],
                                          "year": data["year"], "period": data["period"],
                                          **filters}))
    return render(
        request, "cash_flow.html",
        cf=data, granularities=[{"key": k, "label": v,
                                 "active": k == data["granularity"]}
                                for k, v in cashflow.GRANULARITIES],
        dims=dims, dimension=chosen_dim, breakdowns=breakdowns, share=share_on,
        base_qs=base_qs,
        filters=filters, filter_labels=cashflow.filter_labels(hid, filters),
        filters_active=bool(filters), filter_options=cashflow.filter_options(hid),
        side=cashflow.normalize_side(side),
        saved=request.query_params.get("saved"),
    )


@app.get("/budget/plan")
def legacy_budget_plan():
    return redirect("/budget", status=302)


@app.get("/api/search")
def api_search(request: Request, q: str = ""):
    """Capped, read-only palette search. A GET so every keystroke can ask."""
    user = current_user(request)
    if user is None:
        return JSONResponse({"error": "sign in"}, status_code=401)
    try:
        payload = search.search(user["household_id"], q, request.url.path,
                                dict(request.query_params))
    except Exception:  # a search hiccup must not break the palette mid-keystroke
        logger.warning("palette search failed", exc_info=True)
        return JSONResponse({"query": q, "groups": [], "count": 0})
    return JSONResponse(payload)


@app.post("/notifications/read")
def notifications_read(request: Request, csrf: str = Form(""), key: str = Form(""),
                       mark_all: str = Form("", alias="all"), next: str = Form("/alerts")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": "Session expired. Try again."}, status_code=400)
        return redirect("/alerts?error=csrf")
    hid = user["household_id"]
    keys: list[str] = []
    if mark_all:
        keys = [a["key"] for a in alerts.evaluate(hid)]
    elif key:
        keys = [key]
    now = db.utcnow()
    for item_key in keys:
        db.execute(
            "INSERT INTO alert_reads(user_id, alert_key, read_at) VALUES (?,?,?)"
            " ON CONFLICT(user_id, alert_key) DO UPDATE SET read_at = excluded.read_at",
            (user["id"], item_key, now))
    if _wants_json(request):
        return JSONResponse({"ok": True, "marked": len(keys)})
    return redirect(safe_next(next, "/alerts"))


def _prefs_reply(request: Request, payload: dict, next_url: str = "/"):
    if _wants_json(request):
        return JSONResponse(payload)
    return redirect(safe_next(next_url, "/"))


@app.post("/prefs/privacy")
def prefs_privacy(request: Request, csrf: str = Form(""), value: str = Form(""),
                  next: str = Form("/")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _prefs_reply(request, {"ok": False, "error": "Session expired. Try again."})
    hidden = str(value).strip().lower() in {"1", "true", "on", "yes"}
    prefs.set(user["id"], privacy=1 if hidden else 0)
    response = _prefs_reply(request, {"ok": True, "privacy": hidden}, next)
    if hidden:
        response.set_cookie("bs_privacy", "1", max_age=config.SESSION_DAYS * 86400,
                            samesite="lax", path="/", secure=_cookie_secure(request))
    else:
        response.delete_cookie("bs_privacy", path="/")
    return response


@app.post("/prefs/theme")
def prefs_theme(request: Request, csrf: str = Form(""), value: str = Form("dark"),
                next: str = Form("/")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _prefs_reply(request, {"ok": False, "error": "Session expired. Try again."})
    theme = value.strip().lower()
    if theme not in {"dark", "light", "system"}:
        theme = "dark"
    prefs.set(user["id"], theme=theme)
    return _prefs_reply(request, {"ok": True, "theme": theme}, next)


@app.post("/prefs/sidebar")
def prefs_sidebar(request: Request, csrf: str = Form(""), value: str = Form("0"),
                  next: str = Form("/")):
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _prefs_reply(request, {"ok": False, "error": "Session expired. Try again."})
    collapsed = str(value).strip().lower() in {"1", "true", "on", "yes"}
    prefs.set(user["id"], sidebar_collapsed=1 if collapsed else 0)
    return _prefs_reply(request, {"ok": True, "collapsed": collapsed}, next)


@app.post("/prefs/display")
def prefs_display(request: Request, csrf: str = Form(""), theme: str = Form("dark"),
                  density: str = Form("comfortable"), privacy: str = Form("")):
    """Settings → Display. Saved through the same data-save fetch contract."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.", tab="display")
    values = {
        "theme": theme if theme in {"dark", "light", "system"} else "dark",
        "density": density if density in {"comfortable", "compact"} else "comfortable",
        "privacy": 1 if privacy else 0,
    }
    prefs.set(user["id"], **values)
    if values["privacy"]:
        _saved_response = _saved(request, "display", "Display saved.")
        _saved_response.set_cookie("bs_privacy", "1", max_age=config.SESSION_DAYS * 86400,
                                   samesite="lax", path="/", secure=_cookie_secure(request))
        return _saved_response
    _saved_response = _saved(request, "display", "Display saved.")
    _saved_response.delete_cookie("bs_privacy", path="/")
    return _saved_response


@app.post("/prefs/preferences")
def prefs_preferences(request: Request, csrf: str = Form(""), default_range: str = Form("this_month"),
                      first_day_of_week: str = Form("0"), page_size: str = Form("50"),
                      mark_new_review: str = Form(""), mark_uncategorized_review: str = Form(""),
                      allow_pending_edits: str = Form(""), show_investment_txns: str = Form("")):
    """Settings → Preferences. An absent checkbox is an unchecked box (off)."""
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, csrf):
        return _save_error(request, "Session expired. Try again.", tab="preferences")
    try:
        first_day = 1 if int(first_day_of_week) == 1 else 0
    except (TypeError, ValueError):
        first_day = 0
    try:
        size = int(page_size)
    except (TypeError, ValueError):
        size = 50
    if size not in {25, 50, 100, 200}:
        size = 50
    prefs.set(
        user["id"],
        default_range=default_range,
        first_day_of_week=first_day,
        page_size=size,
        mark_new_review=1 if mark_new_review else 0,
        mark_uncategorized_review=1 if mark_uncategorized_review else 0,
        allow_pending_edits=1 if allow_pending_edits else 0,
        show_investment_txns=1 if show_investment_txns else 0,
    )
    return _saved(request, "preferences", "Preferences saved.")


@app.get("/settings/{section}", response_class=HTMLResponse)
def settings_section(request: Request, section: str, linked: int = 0, error: str = "",
                     reconnected: int = 0, saved: str = ""):
    """Routed Settings pages. The old `?tab=` URLs render the same template."""
    if section not in SETTINGS_SECTION_KEYS:
        raise HTTPException(status_code=404)
    if section != "institutions":
        # A Plaid return only means something on the institutions page.
        linked, error, reconnected = 0, "", 0
    return settings_page(request, linked=linked, error=error, tab=section)


@app.get("/styleguide", response_class=HTMLResponse)
def styleguide(request: Request):
    """The design system on one page. Debug builds only — never the live household."""
    if not _debug_ui():
        raise HTTPException(status_code=404)
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    return render(request, "styleguide.html")



# ---------------------------------------------------------------- Monarch wizard: back
def _monarch_values(saved: dict, accounts: list[dict], categories_rows: list[dict]) -> tuple[dict, dict]:
    """The selects' current values, from the saved decisions when there are any."""
    acct = {row.get("label"): row for row in saved.get("accounts") or []}
    cat = {row.get("name"): row for row in saved.get("categories") or []}
    acct_values, cat_values = {}, {}
    for entry in accounts:
        row = acct.get(entry["label"]) or entry["suggested"]
        if row.get("mode") == "keep":
            acct_values[entry["label"]] = f"keep:{row['account_id']}"
        elif row.get("mode") == "skip":
            acct_values[entry["label"]] = "skip"
        else:
            acct_values[entry["label"]] = "create"
    for entry in categories_rows:
        row = cat.get(entry["name"]) or entry["suggested"]
        mode = row.get("mode")
        if mode == "existing" and row.get("category_id"):
            cat_values[entry["name"]] = f"existing:{row['category_id']}"
        elif mode == "transfer":
            cat_values[entry["name"]] = "transfer"
        elif mode == "new":
            cat_values[entry["name"]] = f"new:{row.get('group') or 'Other'}"
        else:
            cat_values[entry["name"]] = "none"
    return acct_values, cat_values


@app.post("/settings/data/import/monarch/back", response_class=HTMLResponse)
async def monarch_import_back(request: Request):
    form = await request.form()
    user = _require_or_redirect(request)
    if user is None:
        return redirect("/login")
    if not csrf_ok(request, str(form.get("csrf") or "")):
        return redirect("/settings/data/import/monarch?error=csrf")
    hid = user["household_id"]
    token = str(form.get("token") or "")
    bal_token = str(form.get("bal_token") or "")
    to = str(form.get("to") or "accounts")
    try:
        parsed = monarch_import.parse_transactions(csv_import.file_path(token).read_bytes())
    except (csv_import.ImportError_, monarch_import.ImportError_) as exc:
        return redirect(f"/settings/data/import/monarch?error={quote(str(exc))}")
    saved = _monarch_load_map(token)
    accounts = monarch_import.suggest_accounts(hid, _monarch_account_counts(parsed))
    categories_rows = monarch_import.suggest_categories(hid, _monarch_category_counts(parsed))
    acct_values, cat_values = _monarch_values(saved, accounts, categories_rows)
    if to == "accounts":
        return render(request, "import_monarch.html", **_monarch_extra(hid), step="accounts", token=token,
                      bal_token=bal_token, parsed=parsed, accounts=accounts, categories=[],
                      plan=None, batch=None, history=[], error="", balances=None, result=None,
                      step_index=2, acct_values=acct_values, cat_values={},
                      filename=saved.get("filename") or "")
    return render(request, "import_monarch.html", **_monarch_extra(hid), step="categories", token=token,
                  bal_token=bal_token, parsed=parsed, accounts=accounts,
                  categories=categories_rows, plan=None, batch=None, history=[], error="",
                  balances=None, result=None, step_index=3, acct_values=acct_values,
                  cat_values=cat_values, filename=saved.get("filename") or "")


@app.exception_handler(404)
async def not_found(request: Request, _exc):
    return render(request, "404.html", status_code=404)
