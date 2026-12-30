"""P1 — the 2.0 shell and design system.

Covers what a later phase could break silently: the navigation resolving every link, the
old URLs, the per-user preferences (theme, privacy, sidebar, display), the command
palette's search, the notification bell, every Settings sub-page, and the rules the
design system exists to keep (no localStorage, no inline handlers or styles, one money
filter, light/dark/system tokens).
"""
from __future__ import annotations

import os
import re

import pytest
from fastapi.testclient import TestClient

from app import config, db, prefs, txns
from app.main import app

PASSWORD = "correct horse battery staple"


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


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


def make_household(client: TestClient, email: str = "alex@example.com", name: str = "Alex"):
    page = client.get("/setup")
    client.post(
        "/setup",
        data={"csrf": csrf_of(page.text), "household": "The Banana Stand", "name": name,
              "email": email, "password": PASSWORD, "password2": PASSWORD, "hint": ""},
        follow_redirects=False,
    )
    page = client.get("/login")
    client.post("/login", data={"csrf": csrf_of(page.text), "email": email,
                                "password": PASSWORD}, follow_redirects=False)
    return client


def add_account(client: TestClient, name: str = "Checking", balance: str = "1000.00") -> int:
    page = client.get("/accounts/new")
    client.post("/accounts", data={"csrf": csrf_of(page.text), "type": "checking", "name": name,
                                   "institution": "Chase", "mask": "4821", "balance": balance,
                                   "credit_limit": "", "include_net": "on", "include_budget": "on"},
                follow_redirects=False)
    return db.query_one("SELECT id FROM accounts WHERE name = ?", (name,))["id"]


def hid() -> int:
    return db.query_one("SELECT id FROM households")["id"]


def uid() -> int:
    return db.query_one("SELECT id FROM users")["id"]


def add_txn(account_id: int, cents: int, merchant: str, day: str | None = None) -> int:
    return txns.create(hid(), account_id, day or db.local_today().isoformat(), cents, merchant)


def active_in(page: str, href: str) -> bool:
    return re.search(rf'href="{re.escape(href)}"[^>]*aria-current="page"', page) is not None


# ---------------------------------------------------------------- navigation
def test_every_nav_item_resolves(client):
    make_household(client)
    page = client.get("/").text
    hrefs = re.findall(r'class="side-link[^"]*" href="([^"]+)"', page)
    assert hrefs, "the sidebar rendered no links"
    # Dashboard, Accounts, Transactions, Cash Flow, Reports, Budget, Recurring, Goals,
    # Investments, Forecasting and Settings — the order the spec fixes.
    labels = re.findall(r'class="side-link[^"]*" href="[^"]+"[^>]*>\s*<span class="side-ico">.*?</span>\s*<span class="side-label">([^<]+)</span>', page, re.S)
    assert labels[:10] == ["Dashboard", "Accounts", "Transactions", "Cash Flow", "Reports",
                           "Budget", "Recurring", "Goals", "Investments", "Retirement"]
    for href in hrefs:
        response = client.get(href)
        assert response.status_code == 200, href
        assert "huge mistake" not in response.text, href     # the 404 page's copy


def test_old_urls_redirect_to_their_new_home(client):
    make_household(client)
    cases = {
        "/dashboard": "/",
        "/portfolio": "/investments",
        "/performance": "/investments?tab=performance",
        "/budget/plan": "/budget",
    }
    for old, new in cases.items():
        response = client.get(old, follow_redirects=False)
        assert response.status_code in (301, 302), old
        assert response.headers["location"] == new, old
    # P4a built Investments and P4b built Recurring, so those render their own page.
    # 2.0.2 retired Forecasting and the separate cash forecast: one Retirement home.
    response = client.get("/recurring", follow_redirects=False)
    assert response.status_code == 200
    assert "Monthly" in response.text
    for retired in ("/forecast", "/forecasting"):
        moved = client.get(retired, follow_redirects=False)
        assert moved.status_code in (301, 302), retired
        assert moved.headers["location"] == "/retirement", retired
    plan = client.get("/retirement", follow_redirects=False)
    assert plan.status_code == 200
    assert "Retirement" in plan.text
    for gone in ("Your future", "Life events", "Can I afford this?"):
        assert gone not in plan.text, gone
    response = client.get("/investments", follow_redirects=False)
    assert response.status_code == 200
    assert "Holdings" in response.text
    response = client.get("/cash-flow", follow_redirects=False)
    assert response.status_code == 200
    page = client.get("/reports?from=cash-flow", follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/cash-flow"


def test_cash_flow_page_renders_its_own_view(client):
    make_household(client)
    page = client.get("/cash-flow")
    assert page.status_code == 200
    assert "cf-chart" in page.text
    assert "Cash Flow is being rebuilt" not in page.text
    assert active_in(page.text, "/cash-flow")
    assert not active_in(page.text, "/reports")


def test_settings_parent_stays_lit_on_legacy_child_pages(client):
    make_household(client)
    for path in ("/settings", "/settings/display", "/categories", "/rules"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert active_in(page.text, "/settings"), path


def test_phone_strip_keeps_seven_tabs_and_an_active_one(client):
    make_household(client)
    page = client.get("/transactions").text
    strip = page.split('<nav class="tabbar"', 1)[1].split("</nav>", 1)[0]
    labels = re.findall(r'>([^<>]+)</a>', strip)
    assert labels == ["Dashboard", "Accounts", "Transactions", "Cash Flow", "Reports",
                      "Budget", "Recurring"]
    assert 'class="active"' in strip
    # The swipe ring needs at least two links and one active tab.
    assert strip.count("<a href=") == 7


def test_page_header_carries_title_subtitle_and_actions(client):
    make_household(client)
    html = client.get("/accounts").text
    assert 'class="page-head"' in html
    # The section is Accounts; its landing tab is the Overview.
    assert "<h1>Overview</h1>" in html
    assert 'aria-label="Accounts sections"' in html
    assert "/accounts/new" in html and "Add account" in html
    reports = client.get("/reports").text
    assert "<h1>Reports</h1>" in reports
    assert 'class="sub"' in reports


# ---------------------------------------------------------------- design-system rules
def test_no_inline_handlers_or_styles_in_the_shell(client):
    make_household(client)
    for path in ("/", "/transactions", "/settings", "/settings/display", "/settings/preferences",
                 "/styleguide"):
        html = client.get(path).text
        assert "onclick=" not in html, path
        assert "onchange=" not in html, path
        assert not re.search(r'<[^>]+\sstyle="', html), path


def test_no_localstorage_for_server_backed_data():
    root = config.STATIC_DIR / "js"
    for path in root.glob("*.js"):
        text = path.read_text(encoding="utf-8")
        assert "localStorage" not in text, path.name


def test_money_renderer_is_the_one_filter():
    templates = config.TEMPLATES_DIR
    offenders = []
    for path in templates.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        if "|usd" in text:
            offenders.append(f"{path.name}: |usd")
        # A literal dollar amount typed into markup cannot be blurred.
        if re.search(r">\s*\$[0-9][0-9,.]*\s*<", text):
            offenders.append(f"{path.name}: literal amount")
        # `money_plain` is for attributes and <title>; used as visible text it bypasses the
        # `.mny` hook and emphatically is not blurred.
        for match in re.finditer(r"\|money_plain", text):
            tail = text[match.end():match.end() + 120]
            stop = min([i for i in (tail.find("<"), tail.find(">")) if i >= 0] or [len(tail)])
            in_attribute = '"' in tail[:stop]
            open_tag = text[text.rfind("<", 0, match.start()):match.start()]
            carries_hook = "mny" in open_tag or "<title" in open_tag
            if not (in_attribute or carries_hook):
                offenders.append(f"{path.name}: money_plain in text")
    assert offenders == []


def test_tokens_cover_light_dark_and_system():
    css = (config.STATIC_DIR / "css" / "tokens.css").read_text(encoding="utf-8")
    assert ':root[data-theme="dark"]' in css
    assert ':root[data-theme="light"]' in css
    assert ':root[data-theme="system"]' in css
    assert "prefers-color-scheme: light" in css


def test_reduced_motion_and_focus_rules_exist():
    css = (config.STATIC_DIR / "css" / "shell.css").read_text(encoding="utf-8")
    assert "prefers-reduced-motion: reduce" in css
    app_css = (config.STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert ":focus-visible" in app_css
    # Every money-bearing value wears the hook privacy mode blurs.
    assert "html.is-private .mny" in app_css


# ---------------------------------------------------------------- theme & privacy
def test_theme_defaults_dark_and_persists(client):
    make_household(client)
    assert 'data-theme="dark"' in client.get("/").text
    token = csrf_of(client.get("/").text)
    response = client.post("/prefs/theme", data={"csrf": token, "value": "light"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json() == {"ok": True, "theme": "light"}
    page = client.get("/")
    assert 'data-theme="light"' in page.text
    assert 'data-pref="light"' in page.text
    assert prefs.get(uid(), "theme") == "light"


def test_theme_system_is_stored_not_resolved(client):
    make_household(client)
    token = csrf_of(client.get("/").text)
    client.post("/prefs/theme", data={"csrf": token, "value": "system"},
                headers={"X-Requested-With": "fetch"})
    page = client.get("/").text
    assert 'data-theme="system"' in page
    assert 'data-pref="system"' in page


def test_an_unknown_theme_falls_back_to_dark(client):
    make_household(client)
    token = csrf_of(client.get("/").text)
    response = client.post("/prefs/theme", data={"csrf": token, "value": "neon"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["theme"] == "dark"
    assert prefs.get(uid(), "theme") == "dark"


def test_privacy_is_server_rendered_and_persisted(client):
    make_household(client)
    page = client.get("/")
    assert "is-private" not in page.text.split("<body", 1)[0]
    token = csrf_of(page.text)
    response = client.post("/prefs/privacy", data={"csrf": token, "value": "1"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["privacy"] is True
    assert response.cookies.get("bs_privacy") == "1"
    page = client.get("/")
    assert 'class="is-private"' in page.text
    assert prefs.get(uid(), "privacy") == 1

    token = csrf_of(page.text)
    response = client.post("/prefs/privacy", data={"csrf": token, "value": "0"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["privacy"] is False
    assert "is-private" not in client.get("/").text.split("<body", 1)[0]
    assert prefs.get(uid(), "privacy") == 0


def test_preferences_refuse_a_post_without_csrf(client):
    make_household(client)
    response = client.post("/prefs/privacy", data={"csrf": "nope", "value": "1"},
                           headers={"X-Requested-With": "fetch"})
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert prefs.get(uid(), "privacy") == 0


def test_sidebar_collapse_persists_in_the_database(client):
    make_household(client)
    token = csrf_of(client.get("/").text)
    client.post("/prefs/sidebar", data={"csrf": token, "value": "1"},
                headers={"X-Requested-With": "fetch"})
    page = client.get("/")
    assert "is-nav-collapsed" in page.text.split(">", 1)[0] + page.text.split("<body", 1)[1].split(">", 1)[0]
    assert 'aria-pressed="true"' in page.text
    assert prefs.get(uid(), "sidebar_collapsed") == 1


def test_preferences_are_per_user(client):
    make_household(client)
    token = csrf_of(client.get("/").text)
    client.post("/prefs/theme", data={"csrf": token, "value": "light"},
                headers={"X-Requested-With": "fetch"})
    db.execute(
        "INSERT INTO users(household_id, email, display_name, password_hash, created_at)"
        " VALUES (?,?,?,?,?)",
        (hid(), "sam", "Sam", "$argon2id$placeholder", db.utcnow()))
    second = db.query_one("SELECT id FROM users WHERE email = 'sam'")["id"]
    assert prefs.get(second, "theme") == "dark"
    assert prefs.get(uid(), "theme") == "light"


def test_display_form_saves_every_field(client):
    make_household(client)
    token = csrf_of(client.get("/settings/display").text)
    response = client.post("/prefs/display",
                           data={"csrf": token, "theme": "light", "density": "compact",
                                 "privacy": "1"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["ok"] is True
    stored = prefs.get(uid())
    assert stored["theme"] == "light"
    assert stored["density"] == "compact"
    assert stored["privacy"] == 1
    page = client.get("/settings/display")
    assert "Display saved" in page.text or "Light" in page.text
    assert 'data-density="compact"' in page.text


def test_preferences_form_saves_and_an_unchecked_box_is_off(client):
    make_household(client)
    token = csrf_of(client.get("/settings/preferences").text)
    response = client.post("/prefs/preferences",
                           data={"csrf": token, "default_range": "last_30",
                                 "first_day_of_week": "1", "page_size": "100",
                                 "mark_new_review": "1"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["ok"] is True
    stored = prefs.get(uid())
    assert stored["default_range"] == "last_30"
    assert stored["first_day_of_week"] == 1
    assert stored["page_size"] == 100
    assert stored["mark_new_review"] == 1
    assert stored["mark_uncategorized_review"] == 0
    assert stored["allow_pending_edits"] == 0


# ---------------------------------------------------------------- command palette
def test_search_requires_a_session(client):
    make_household(client)
    client.cookies.clear()
    assert client.get("/api/search?q=a").status_code == 401


def test_search_finds_a_transaction_account_and_page(client):
    make_household(client)
    account = add_account(client, "ZZZ Checking")
    add_txn(account, -1250, "ZZZ Coffee Roasters")
    data = client.get("/api/search?q=ZZZ").json()
    groups = {group["key"]: group["items"] for group in data["groups"]}
    assert any("ZZZ Coffee" in item["label"] for item in groups["transactions"])
    assert any("ZZZ Checking" in item["label"] for item in groups["accounts"])
    txn_item = next(item for item in groups["transactions"] if "ZZZ Coffee" in item["label"])
    assert txn_item["amount_cents"] == -1250            # integer cents, never a float
    assert txn_item["href"].startswith("/transactions/")

    page_hit = client.get("/api/search?q=budget").json()
    pages = next(g for g in page_hit["groups"] if g["key"] == "pages")
    assert any(item["href"] == "/budget" for item in pages["items"])


def test_search_is_capped(client):
    make_household(client)
    account = add_account(client)
    for i in range(12):
        add_txn(account, -100 - i, f"ZZZ Shop {i}")
    data = client.get("/api/search?q=ZZZ").json()
    txn_group = next(g for g in data["groups"] if g["key"] == "transactions")
    assert len(txn_group["items"]) == 6


def test_search_escapes_like_wildcards(client):
    make_household(client)
    account = add_account(client)
    add_txn(account, -100, "ZZZ Shop")
    data = client.get("/api/search", params={"q": "%"}).json()
    assert data["count"] == 0, data


def test_search_offers_actions_and_scopes_to_the_household(client):
    make_household(client)
    data = client.get("/api/search?q=").json()
    actions = next(g for g in data["groups"] if g["key"] == "actions")["items"]
    labels = [item["label"] for item in actions]
    assert "Add transaction" in labels
    assert "Toggle privacy mode" in labels
    assert any(item.get("action") == "theme" for item in actions)

    # A second household's rows never appear in the first one's results.
    other = db.execute("INSERT INTO households(name, buffer_cents, created_at) VALUES (?,?,?)",
                       ("Other", 0, db.utcnow()))
    acct = db.execute(
        "INSERT INTO accounts(household_id, name, type, current_balance_cents, is_manual,"
        " created_at, updated_at) VALUES (?,?,?,?,1,?,?)",
        (other, "ZZZ Secret", "checking", 0, db.utcnow(), db.utcnow()))
    txns.create(other, acct, db.local_today().isoformat(), -500, "ZZZ Secret Shop")
    assert client.get("/api/search?q=ZZZ").json()["count"] == 0


# ---------------------------------------------------------------- notification bell
def test_bell_lists_an_alert_with_an_unread_count(client):
    make_household(client)
    account = add_account(client)
    add_txn(account, -90000, "ZZZ Appliance")          # over the $500 large-charge threshold
    page = client.get("/")
    assert "data-bell" in page.text
    assert "data-bell-toggle" in page.text
    assert "data-bell-count" in page.text
    assert "Large charge" in page.text
    assert "data-bell-panel" in page.text


def test_mark_all_read_persists(client):
    make_household(client)
    account = add_account(client)
    add_txn(account, -90000, "ZZZ Appliance")
    page = client.get("/")
    token = csrf_of(page.text)
    response = client.post("/notifications/read", data={"csrf": token, "all": "1"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["ok"] is True
    assert response.json()["marked"] >= 1
    assert db.count("alert_reads") >= 1
    page = client.get("/")
    assert "data-bell-count" not in page.text
    assert "is-unread" not in page.text


def test_mark_one_read_leaves_the_others_unread(client):
    make_household(client)
    account = add_account(client)
    add_txn(account, -90000, "ZZZ Appliance")
    add_txn(account, -80000, "ZZZ Plumber")
    page = client.get("/")
    keys = re.findall(r'data-bell-read="([^"]+)"', page.text)
    assert len(keys) >= 2
    token = csrf_of(page.text)
    client.post("/notifications/read", data={"csrf": token, "key": keys[0]},
                headers={"X-Requested-With": "fetch"})
    rows = db.query_all("SELECT alert_key FROM alert_reads")
    assert [row["alert_key"] for row in rows] == [keys[0]]
    assert "data-bell-count" in client.get("/").text


# ---------------------------------------------------------------- settings area
def test_every_settings_page_loads(client):
    make_household(client)
    pages = {
        "/settings": "Settings",
        "/settings/profile": "Save profile",
        "/settings/display": "Theme",
        "/settings/notifications": "Large charge",
        "/settings/security": "Change password",
        "/settings/household": "Household name",
        "/settings/members": "Members",
        "/settings/preferences": "Default date range",
        "/settings/institutions": "Bank connections",
        "/settings/categories": "Categories",
        "/settings/merchants": "Merchants",
        "/settings/rules": "Rules",
        "/settings/tags": "Tags",
        "/settings/data": "Backups",
        "/settings/about": "MIT",
        "/settings/phone": "Allow devices on this network to connect",
    }
    for path, needle in pages.items():
        page = client.get(path)
        assert page.status_code == 200, path
        assert needle in page.text, (path, needle)
        # The sub-nav is the way between them, and it is on every page.
        assert 'class="set-nav"' in page.text, path


def test_old_settings_tabs_still_render_the_same_sections(client):
    make_household(client)
    assert "Change password" in client.get("/settings?tab=security").text
    assert "Bank connections" in client.get("/settings?tab=bank").text
    assert "MIT" in client.get("/settings?tab=about").text
    assert "Backups" in client.get("/settings?tab=manage").text
    assert "Save profile" in client.get("/settings?tab=nonsense").text


def test_unknown_settings_section_is_a_real_404(client):
    make_household(client)
    assert client.get("/settings/nonsense").status_code == 404


def test_settings_categories_list_the_groups(client):
    make_household(client)
    page = client.get("/settings/categories").text
    assert "Income" in page
    assert 'class="cat-group"' in page
    assert 'href="/categories/' in page


def test_settings_data_links_the_existing_exports(client):
    make_household(client)
    page = client.get("/settings/data").text
    assert "/reports/export.csv?month=" in page
    assert "/import" in page and "/trash" in page and "/audit" in page
    assert "/settings/recovery" in page


def test_settings_notifications_save_the_thresholds(client):
    make_household(client)
    token = csrf_of(client.get("/settings/notifications").text)
    response = client.post("/alerts/settings",
                           data={"csrf": token, "large_txn": "750.00", "bill_days": "5",
                                 "forecast_days": "45", "next": "/settings/notifications"},
                           headers={"X-Requested-With": "fetch"})
    assert response.json()["ok"] is True
    assert db.query_one(
        "SELECT value_json FROM settings WHERE key = 'alert_large_txn_cents'")["value_json"] == "75000"
    assert db.query_one(
        "SELECT value_json FROM settings WHERE key = 'alert_low_days'")["value_json"] == "5"


def test_styleguide_visibility_matrix():
    from app.main import debug_ui_allowed

    assert debug_ui_allowed(edition="desktop", production=False, under_pytest=True, override=False)
    assert not debug_ui_allowed(edition="desktop", production=True, under_pytest=True, override=False)
    assert debug_ui_allowed(edition="desktop", production=True, under_pytest=False, override=True)
    # The household server never shows it, even in a development run.
    assert not debug_ui_allowed(edition="home", production=False, under_pytest=False, override=False)
    assert debug_ui_allowed(edition="home", production=False, under_pytest=False, override=True)


def test_styleguide_is_a_debug_surface_only(client, monkeypatch):
    make_household(client)
    assert client.get("/styleguide").status_code == 200
    monkeypatch.setattr(config, "is_production", lambda: True)
    assert client.get("/styleguide").status_code == 404


def test_styleguide_draws_the_whole_kit(client):
    make_household(client)
    page = client.get("/styleguide").text
    for hook in ('class="tile"', 'class="pill pill-pos"', 'class="seg"', 'class="tbl"',
                 'class="prog"', 'class="switch"', 'class="empty"', 'class="skel',
                 'class="drawer', 'class="palette'):
        assert hook in page, hook
