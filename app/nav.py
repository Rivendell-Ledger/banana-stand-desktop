"""One definition of the Stand's navigation: sidebar, phone strip and drawer.

Every surface that lists pages (the sidebar, the 390px tab strip, the hamburger drawer,
the command palette's "Go to" group and the old-URL redirects) reads from here, so a
route can never appear in one place and 404 in another.
"""
from __future__ import annotations

# key, label, href, icon, extra path prefixes that belong to the section
NAV_ITEMS: tuple[dict, ...] = (
    {"key": "dashboard", "label": "Dashboard", "href": "/", "icon": "grid",
     "prefixes": (), "desc": "Today at a glance"},
    {"key": "accounts", "label": "Accounts", "href": "/accounts", "icon": "layers",
     "prefixes": ("/accounts", "/net-worth"), "desc": "Every balance and the net-worth trend"},
    {"key": "transactions", "label": "Transactions", "href": "/transactions", "icon": "list",
     "prefixes": ("/transactions", "/trash"), "desc": "The ledger, searchable"},
    {"key": "cashflow", "label": "Cash Flow", "href": "/cash-flow", "icon": "bars",
     "prefixes": ("/cash-flow",), "desc": "Money in, money out, month by month"},
    {"key": "reports", "label": "Reports", "href": "/reports", "icon": "pie",
     "prefixes": ("/reports",), "desc": "Where the month went"},
    {"key": "budget", "label": "Budget", "href": "/budget", "icon": "wallet",
     "prefixes": ("/budget",), "desc": "Plan versus actual"},
    {"key": "recurring", "label": "Recurring", "href": "/recurring", "icon": "repeat",
     "prefixes": ("/bills", "/recurring"), "desc": "Bills and income that come around"},
    {"key": "goals", "label": "Goals", "href": "/goals", "icon": "target",
     "prefixes": ("/goals",), "desc": "What the money is for"},
    {"key": "investments", "label": "Investments", "href": "/investments", "icon": "trend",
     "prefixes": ("/portfolio", "/performance", "/investments"), "desc": "Holdings, performance, options, bitcoin"},
    {"key": "forecasting", "label": "Retirement", "href": "/retirement", "icon": "compass",
     "prefixes": ("/retirement", "/forecast", "/forecasting"), "desc": "The retirement plan"},
)

SETTINGS_ITEM = {"key": "settings", "label": "Settings", "href": "/settings", "icon": "gear",
                 "prefixes": ("/settings", "/categories", "/rules"), "desc": "Account, display, data"}

# The phone strip keeps the seven most-used sections; everything else lives one tap away
# in the hamburger drawer. Order matters — the swipe ring follows this list.
STRIP_KEYS = ("dashboard", "accounts", "transactions", "cashflow", "reports", "budget", "recurring")

# Settings is a routed area with its own sub-navigation, grouped like the rest of the shell.
SETTINGS_SECTIONS: tuple[dict, ...] = (
    {"group": "Account", "items": (
        {"key": "profile", "label": "Profile", "href": "/settings/profile"},
        {"key": "display", "label": "Display", "href": "/settings/display"},
        {"key": "dashboard", "label": "Dashboard", "href": "/settings/dashboard"},
        {"key": "notifications", "label": "Notifications", "href": "/settings/notifications"},
        {"key": "security", "label": "Security", "href": "/settings/security"},
    )},
    {"group": "Household", "items": (
        {"key": "household", "label": "Household", "href": "/settings/household"},
        {"key": "members", "label": "Members", "href": "/settings/members"},
        {"key": "preferences", "label": "Preferences", "href": "/settings/preferences"},
        {"key": "institutions", "label": "Institutions", "href": "/settings/institutions"},
        {"key": "categories", "label": "Categories", "href": "/settings/categories"},
        {"key": "merchants", "label": "Merchants", "href": "/settings/merchants"},
        {"key": "rules", "label": "Rules", "href": "/settings/rules"},
        {"key": "tags", "label": "Tags", "href": "/settings/tags"},
        {"key": "data", "label": "Data", "href": "/settings/data"},
    )},
)

# Old settings tabs (and their query string) still land on the right page. `bank` keeps
# its name as an alias because Plaid's return URLs and the household's bookmarks use it.
SETTINGS_ALIASES = {
    "bank": "institutions",
    "plaid": "institutions",
    "manage": "data",
    "phone": "phone",
    "updates": "updates",
}

# Old top-level URLs → their new home. P1 renames screens; it never removes a URL.
# P4a made Investments the real page at `/investments`, so the alias flipped: `/portfolio`
# and `/performance` now point *at* it.
PAGE_REDIRECTS = {
    "/dashboard": "/",
    "/networth": "/net-worth",
    "/cashflow": "/cash-flow",
    "/portfolio": "/investments",
    "/performance": "/investments?tab=performance",
    "/budget/plan": "/budget",
}

# Routes that exist in the nav but whose screen arrives in a later phase: the redirect
# target plus the notice shown there. Never a dead link, never a silent 404.
# Cash Flow graduated to its own page in P3, so nothing is soft-landed today; the map
# stays because it is the shape a later phase uses rather than a second mechanism.
SOFT_LANDINGS: dict[str, dict] = {}


def all_items(include_settings: bool = True) -> list[dict]:
    items = [dict(item) for item in NAV_ITEMS]
    if include_settings:
        items.append(dict(SETTINGS_ITEM))
    return items


def active_key(path: str, query: dict | None = None) -> str:
    """Which nav item owns this URL. Child pages keep the parent lit."""
    path = path or "/"
    query = query or {}
    # Cash Flow's screen is not built yet and lands on Reports; the marker query string is
    # what keeps the right item lit while the user is looking at that view.
    if path == "/reports" and (query.get("from") == "cash-flow"):
        return "cashflow"
    for item in all_items():
        if item["key"] == "dashboard":
            if path == "/":
                return "dashboard"
            continue
        for prefix in item["prefixes"]:
            if path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + "?"):
                return item["key"]
    return ""


def nav_for(path: str, query: dict | None = None, badges: dict | None = None) -> list[dict]:
    """The sidebar's items with `active` and any badge count resolved."""
    active = active_key(path, query)
    badges = badges or {}
    out = []
    for item in all_items():
        row = dict(item)
        row["active"] = item["key"] == active
        row["badge"] = int(badges.get(item["key"]) or 0)
        out.append(row)
    return out


def strip_for(path: str, query: dict | None = None) -> list[dict]:
    items = {item["key"]: item for item in nav_for(path, query)}
    return [items[key] for key in STRIP_KEYS if key in items]


def palette_pages(path: str, query: dict | None = None) -> list[dict]:
    """Every page as a search result (label, href, section)."""
    rows = []
    for item in nav_for(path, query):
        rows.append({"kind": "page", "label": item["label"], "href": item["href"],
                     "detail": item["desc"], "icon": item["icon"]})
    for group in SETTINGS_SECTIONS:
        for item in group["items"]:
            rows.append({"kind": "page", "label": f"Settings · {item['label']}",
                         "href": item["href"], "detail": group["group"], "icon": "gear"})
    rows.append({"kind": "page", "label": "Bills & income (classic URL)", "href": "/bills",
                 "detail": "Same screen as Recurring", "icon": "repeat"})
    return rows
