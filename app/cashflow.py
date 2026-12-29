"""Cash Flow: money in and out over time, with the period's breakdown.

Every number here comes from :mod:`app.spend` — the same row set Home, Reports, Budget
and the ledger print. Nothing in this module re-derives income or spend; it only groups
the canonical rows into periods, dimensions and a chart geometry.

The filter model is ``txns._where``, the ledger's own predicate, so a Cash Flow filter
cannot mean something different from the same filter on the Transactions page.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from urllib.parse import urlencode

from . import db, money, spend, txns, txledger

GRANULARITIES = (
    ("monthly", "Monthly"),
    ("quarterly", "Quarterly"),
    ("yearly", "Yearly"),
)
DIMENSIONS = (
    ("category", "Category"),
    ("group", "Group"),
    ("merchant", "Merchant"),
    ("tag", "Tag"),
    ("account", "Account"),
)
SIDES = (("income", "Income"), ("expense", "Expenses"))

# The only filters Cash Flow and Reports offer: the same keys the ledger understands, so
# the drill-through URL and the totals are the same predicate.
FILTER_KEYS = ("account_id", "owner", "tags")


def normalize_granularity(value: str | None) -> str:
    return value if value in {key for key, _ in GRANULARITIES} else "monthly"


def normalize_dimension(value: str | None) -> str:
    return value if value in {key for key, _ in DIMENSIONS} else "category"


def normalize_side(value: str | None) -> str:
    return "income" if value == "income" else "expense"


def filters_from(params) -> dict:
    """The filter subset of a query string (multi-selects stay comma strings)."""
    out = {}
    for key in FILTER_KEYS:
        value = params.get(key) if hasattr(params, "get") else None
        if value:
            out[key] = str(value)
    return out


def filter_qs(filters: dict) -> str:
    """``&account_id=…`` for links, or an empty string."""
    clean = {key: value for key, value in filters.items() if value}
    return ("&" + urlencode(clean)) if clean else ""


def rows_between(household_id: int, start: str, end: str, filters: dict | None = None) -> list[dict]:
    """Canonical spend rows for a date range, narrowed by the ledger's own predicate."""
    filters = filters or {}
    if not filters:
        return spend.between(household_id, start, end)
    where, params = txns._where(household_id, dict(filters))
    # `_where` already carries the household and the date range only if they were passed;
    # the range is this function's job, so it is added here and the two date bounds are
    # the *effective* date expression every other screen buckets by.
    where = f"({where}) AND {spend.EFFECTIVE} BETWEEN ? AND ?"
    params = list(params) + [start, end]
    return spend.rows(household_id, where=where, params=tuple(params))


# ------------------------------------------------------------------ periods
def _month_bounds(year: int, month: int) -> tuple[str, str]:
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def _periods(granularity: str, anchor_year: int) -> list[dict]:
    """The buckets a chart shows for one anchor year, in reading order."""
    out: list[dict] = []
    if granularity == "monthly":
        for month in range(1, 13):
            start, end = _month_bounds(anchor_year, month)
            out.append({"key": f"{anchor_year:04d}-{month:02d}",
                        "label": f"{calendar.month_name[month]} {anchor_year}",
                        "short": calendar.month_abbr[month],
                        "start": start, "end": end})
    elif granularity == "quarterly":
        for quarter in range(1, 5):
            first, last = quarter * 3 - 2, quarter * 3
            start = _month_bounds(anchor_year, first)[0]
            end = _month_bounds(anchor_year, last)[1]
            out.append({"key": f"{anchor_year:04d}-Q{quarter}",
                        "label": f"Q{quarter} {anchor_year}", "short": f"Q{quarter}",
                        "start": start, "end": end})
    else:
        for year in range(anchor_year - 4, anchor_year + 1):
            out.append({"key": f"{year:04d}", "label": str(year), "short": str(year),
                        "start": f"{year:04d}-01-01", "end": f"{year:04d}-12-31"})
    return out


def default_period(granularity: str, today: date) -> str:
    if granularity == "monthly":
        return today.strftime("%Y-%m")
    if granularity == "quarterly":
        return f"{today.year:04d}-Q{(today.month - 1) // 3 + 1}"
    return f"{today.year:04d}"


def normalize_period(granularity: str, value: str | None, today: date) -> str:
    """A hand-typed period falls back to the current one instead of raising."""
    text = str(value or "").strip()
    if granularity == "monthly":
        if len(text) == 7 and text[4] == "-" and text[:4].isdigit() and text[5:].isdigit():
            if 1 <= int(text[5:]) <= 12 and 2000 <= int(text[:4]) <= 2100:
                return text
    elif granularity == "quarterly":
        if len(text) == 7 and text[4:6] == "-Q" and text[:4].isdigit() and text[6] in "1234":
            return text
    elif granularity == "yearly":
        if len(text) == 4 and text.isdigit() and 2000 <= int(text) <= 2100:
            return text
    return default_period(granularity, today)


def normalize_year(value: str | None, today: date) -> int:
    try:
        year = int(str(value)[:4])
    except (TypeError, ValueError):
        return today.year
    return year if 2000 <= year <= 2100 else today.year


def _reset_year(granularity: str, year: int) -> int:
    return year if granularity == "yearly" else year


def bucket_for(periods: list[dict], key: str) -> dict:
    return next((p for p in periods if p["key"] == key), periods[0])


# ------------------------------------------------------------------ series
def _pace(today: date, start: str, end: str) -> float | None:
    """How far through the period today is (0 < f <= 1), or None when it is not running.

    A period that ended is not projected; one that has not started has nothing to pace.
    """
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if today < first or today > last:
        return None
    span = (last - first).days + 1
    return min(1.0, ((today - first).days + 1) / max(1, span))


def series(household_id: int, granularity: str = "monthly", year: int | str | None = None,
           period: str | None = None, filters: dict | None = None,
           today: date | None = None) -> dict:
    """The bar chart's data plus the selected period's totals.

    A period still in progress is *projected*: its bars are scaled by how far through the
    period today is, and every projected figure is labelled as a projection — the chart
    never presents an in-progress month as if it were finished.
    """
    today = today or db.local_today()
    granularity = normalize_granularity(granularity)
    year = normalize_year(str(year) if year else None, today)
    filters = filters or {}
    periods = _periods(granularity, year)
    period = normalize_period(granularity, period, today)

    first, last = periods[0]["start"], periods[-1]["end"]
    by_month = spend.monthly_totals(household_id, first, last) if not filters else {}
    if filters:
        # A filtered view buckets the filtered rows itself — same list predicate, so the
        # filtered total and the unfiltered one differ by exactly the rows excluded.
        by_month = {}
        for row in rows_between(household_id, first, last, filters):
            key = (row["effective_on"] or "")[:7]
            bucket = by_month.setdefault(key, {"income_cents": 0, "expense_cents": 0,
                                               "net_cents": 0, "count": 0})
            cents = int(row["amount_cents"])
            if row["kind"] == "income":
                bucket["income_cents"] += cents
            else:
                bucket["expense_cents"] -= cents
            bucket["count"] += 1

    buckets = []
    for item in periods:
        months = [f"{item['start'][:4]}-{m:02d}" for m in range(
            int(item["start"][5:7]), int(item["end"][5:7]) + 1)]
        income = sum(int(by_month.get(m, {}).get("income_cents", 0)) for m in months)
        expense = sum(int(by_month.get(m, {}).get("expense_cents", 0)) for m in months)
        count = sum(int(by_month.get(m, {}).get("count", 0)) for m in months)
        pace = _pace(today, item["start"], item["end"])
        projected = pace is not None and pace < 1
        income_proj = round(income / pace) if projected and pace else income
        expense_proj = round(expense / pace) if projected and pace else expense
        row = {
            **item,
            "income_cents": income,
            "expense_cents": expense,
            "net_cents": income - expense,
            "count": count,
            "pace": round(pace * 100, 1) if pace is not None else None,
            "projected": bool(projected),
            "income_proj_cents": int(income_proj),
            "expense_proj_cents": int(expense_proj),
            "net_proj_cents": int(income_proj - expense_proj),
            "is_current": item["key"] == default_period(granularity, today),
        }
        row["is_selected"] = item["key"] == period
        row["href"] = "?" + urlencode({"granularity": granularity, "year": year,
                                       "period": item["key"], **filters})
        buckets.append(row)

    chosen = bucket_for(buckets, period)
    chosen = dict(chosen)
    chosen["is_selected"] = True
    # The selected period's own totals are the *actual* ones; the projection is a note
    # beside them, never a replacement.
    totals = {"income_cents": chosen["income_cents"], "expense_cents": chosen["expense_cents"],
              "net_cents": chosen["net_cents"], "count": chosen["count"]}
    totals["savings_rate"] = (round(totals["net_cents"] / totals["income_cents"] * 100, 1)
                              if totals["income_cents"] else None)
    if chosen["projected"]:
        totals["income_proj_cents"] = chosen["income_proj_cents"]
        totals["expense_proj_cents"] = chosen["expense_proj_cents"]
        totals["net_proj_cents"] = chosen["net_proj_cents"]

    return {
        "granularity": granularity,
        "granularity_label": dict(GRANULARITIES)[granularity],
        "year": year,
        "prev_year": year - 1,
        "next_year": year + 1,
        "can_next": year < today.year,
        "period": chosen["key"],
        "period_label": chosen["label"],
        "start": chosen["start"],
        "end": chosen["end"],
        "buckets": buckets,
        "selected": chosen,
        "totals": totals,
        "today": today.isoformat(),
        "chart": chart_geometry(buckets),
        "filters": filters,
    }


def chart_geometry(buckets: list[dict], width: int = 900, height: int = 272) -> dict:
    """Server-computed SVG geometry: income up, expenses down, a net line, projections.

    A projected bucket is drawn as an outlined bar continuing the actual one, so the eye
    reads "not finished yet" before the label does.
    """
    if not buckets:
        return {"width": width, "height": height, "bars": [], "net": "", "proj": "",
                "zero": height / 2, "ticks": [], "labels": []}
    pad_top, pad_bottom, pad_side = 18, 26, 46
    peak = max([max(int(b["income_cents"]), int(b["expense_cents"]),
                    int(b["income_proj_cents"]), int(b["expense_proj_cents"]))
                for b in buckets] + [1])
    top = money.nice_top(int(peak * 1.08) if peak > 1 else 1, ticks=2)
    zero = pad_top + (height - pad_top - pad_bottom) / 2
    half = (height - pad_top - pad_bottom) / 2
    step = (width - pad_side * 2) / max(1, len(buckets))
    bar_w = min(42.0, step * 0.44)

    bars: list[dict] = []
    net_points: list[str] = []
    proj_points: list[str] = []
    for index, bucket in enumerate(buckets):
        centre = pad_side + step * (index + 0.5)
        income_h = (int(bucket["income_cents"]) / top) * half if top else 0
        expense_h = (int(bucket["expense_cents"]) / top) * half if top else 0
        proj_income_h = (int(bucket["income_proj_cents"]) / top) * half if top else 0
        proj_expense_h = (int(bucket["expense_proj_cents"]) / top) * half if top else 0
        bars.append({
            "key": bucket["key"],
            "label": bucket["label"],
            "short": bucket["short"],
            "x": round(centre - bar_w / 2, 1),
            "w": round(bar_w, 1),
            "income_y": round(zero - income_h, 1), "income_h": round(income_h, 1),
            "expense_y": round(zero, 1), "expense_h": round(expense_h, 1),
            "proj_income_y": round(zero - proj_income_h, 1),
            "proj_income_h": round(proj_income_h, 1),
            "proj_expense_h": round(proj_expense_h, 1),
            "projected": bucket["projected"],
            "is_current": bucket["is_current"],
            "is_selected": bucket["is_selected"],
            "centre": round(centre, 1),
            "href": bucket["href"],
            "title": (f"{bucket['label']} · {money.format_money(bucket['income_cents'])} in · "
                      f"{money.format_money(bucket['expense_cents'])} out"
                      + (f" · projected {money.format_money(bucket['income_proj_cents'])} / "
                         f"{money.format_money(bucket['expense_proj_cents'])}"
                         if bucket["projected"] else "")),
            "income_cents": bucket["income_cents"],
            "expense_cents": bucket["expense_cents"],
            "net_cents": bucket["net_cents"],
        })
        net_y = zero - (int(bucket["net_cents"]) / top) * half if top else zero
        net_points.append(f"{centre:.1f},{net_y:.1f}")
        if bucket["projected"]:
            proj_y = zero - (int(bucket["net_proj_cents"]) / top) * half if top else zero
            proj_points.append(f"{centre:.1f},{proj_y:.1f}")

    # The dashed leg starts at the last finished bucket so the projection reads as a
    # continuation of the line rather than a second series.
    last_actual = max((i for i, b in enumerate(buckets) if not b["projected"]), default=-1)
    proj_path = ""
    if proj_points and last_actual >= 0:
        proj_path = net_points[last_actual] + " " + " ".join(proj_points)

    # A signed axis: the bar chart reads above and below the zero line. `money.axis_label`
    # only ever labels a magnitude (it is used on charts with no negative side), so the
    # sign is added here rather than teaching every other axis to print one.
    def axis(value: int) -> str:
        return money.axis_label(value) if value >= 0 else "−" + money.axis_label(-value)

    ticks = []
    for step in (-2, -1, 0, 1, 2):
        value = int(top * step / 2)
        ticks.append({"value": value, "label": axis(value),
                      "y": round(zero - (value / top) * half, 1) if top else zero})

    return {
        "width": width, "height": height, "zero": round(zero, 1),
        "top": top, "half": round(half, 1), "bars": bars,
        "net": " ".join(net_points), "proj": proj_path,
        "ticks": sorted(ticks, key=lambda t: t["y"]),
        "labels": [{"x": b["centre"], "text": b["short"]} for b in bars],
        "pad_side": pad_side,
    }


# ------------------------------------------------------------------ breakdown
def _category_index(household_id: int) -> tuple[dict[int, dict], dict[int, int]]:
    """Every category by id, and every id's top-level ancestor."""
    from . import categories
    names = {c["id"]: c for c in categories.list_categories(household_id, include_archived=True)}
    roots: dict[int, int] = {}
    for cat_id in names:
        seen, current = {cat_id}, cat_id
        while True:
            parent = names.get(current, {}).get("parent_id")
            if not parent or parent not in names or parent in seen:
                break
            seen.add(parent)
            current = parent
        roots[cat_id] = current
    return names, roots


def breakdown(household_id: int, start: str, end: str, side: str = "expense",
              dimension: str = "category", filters: dict | None = None,
              limit: int = 0) -> dict:
    """One side of a period, grouped by category, group or merchant.

    Rows carry their share of the side's total, so the "%" column and the bars are the
    same number the total tile shows.
    """
    side = normalize_side(side)
    dimension = normalize_dimension(dimension)
    filters = filters or {}
    names, roots = _category_index(household_id)
    total = 0
    buckets: dict = {}
    tag_map = _tags_for_range(household_id, start, end) if dimension == "tag" else {}

    rows_in_range = rows_between(household_id, start, end, filters)
    for row in rows_in_range:
        if (row["kind"] == "income") != (side == "income"):
            continue
        cents = int(row["amount_cents"])
        amount = cents if side == "income" else -cents
        cat_id = row["category_id"]
        cat = names.get(cat_id) if cat_id is not None else None
        name = (cat or {}).get("name") or "Uncategorized"
        group = (cat or {}).get("group_name") or "Other"
        # Which group bucket this row belongs to, in the same key shape the group dimension
        # uses — so a chart can hang a category under its group without matching on a
        # display label (two groups can share a name, and an ungrouped category has none).
        parent_key = "g:none" if cat_id is None else f"g:{roots.get(cat_id, cat_id)}"
        if dimension == "tag":
            # A row can carry several tags, so it counts once per tag: the rows then
            # overlap by design and the page says so instead of pretending otherwise.
            labels = tag_map.get(row["txn_id"]) or ["No tag"]
            for label in labels:
                bucket = buckets.setdefault("t:" + label.lower(),
                                            {"key": "t:" + label.lower(), "name": label,
                                             "group": "—", "cents": 0, "count": 0,
                                             "category_id": None})
                bucket["cents"] += amount
                bucket["count"] += 1
            total += amount
            continue
        if dimension == "account":
            key = f"a:{row['account_id']}"
            label = row["account_name"] or "Unknown account"
            bucket = buckets.setdefault(key, {"key": key, "name": label, "group": "—",
                                              "cents": 0, "count": 0, "category_id": None})
            bucket["cents"] += amount
            bucket["count"] += 1
            total += amount
            continue
        total += amount
        if dimension == "merchant":
            key = (row["merchant"] or "").strip().lower() or "no-merchant"
            label = (row["merchant"] or "").strip() or "No merchant"
            group = "—"
        elif dimension == "group":
            root = roots.get(cat_id, cat_id) if cat_id is not None else None
            key = f"g:{root}" if root is not None else "g:none"
            label = (names.get(root) or {}).get("name") if root is not None else name
            label = label or name
            group = label
        else:
            key = f"c:{cat_id}" if cat_id is not None else "c:none"
            label = name
        bucket = buckets.setdefault(key, {"key": key, "name": label, "group": group,
                                          "parent_key": parent_key,
                                          "cents": 0, "count": 0, "category_id": cat_id})
        bucket["cents"] += amount
        bucket["count"] += 1

    rows = sorted(buckets.values(), key=lambda b: -b["cents"])
    if limit and len(rows) > limit:
        head, tail = rows[:limit], rows[limit:]
        rows = head + [{"key": "other", "name": f"Other ({len(tail)})", "group": "—",
                        "cents": sum(b["cents"] for b in tail),
                        "count": sum(b["count"] for b in tail),
                        "category_id": None, "other": True}]
    for index, row in enumerate(rows):
        row["share_pct"] = round(row["cents"] / total * 100, 1) if total else 0.0
        row["cls"] = index % 8
        row["emoji"] = txledger.emoji_for(row["name"], side)
        row["group_slug"] = txledger.group_slug(row["group"])
        params = {"from": start, "to": end, "kind": side}
        if dimension == "category" and row.get("category_id") is not None:
            params["category_id"] = row["category_id"]
        elif dimension == "group" and row["key"].startswith("g:") and row["key"] != "g:none":
            params["group_id"] = row["key"][2:]
        elif dimension == "merchant" and not row.get("other"):
            params["merchant"] = row["name"]
        elif dimension == "tag" and row["name"] != "No tag":
            params["tags"] = row["name"]
        elif dimension == "account" and row["key"].startswith("a:"):
            params["account_id"] = row["key"][2:]
        row["href"] = ("/transactions?" + urlencode(params)) if not row.get("other") else ""
        row["label_pct"] = f"{row['share_pct']:.1f}%"
        row["pct"] = row["share_pct"]

    return {
        "dimension": dimension,
        "side": side,
        "start": start,
        "end": end,
        "total_cents": total,
        "rows": rows,
    }


def breakdown_pair(household_id: int, start: str, end: str, dimension: str = "category",
                   filters: dict | None = None, limit: int = 40) -> dict:
    return {
        "income": breakdown(household_id, start, end, "income", dimension, filters, limit),
        "expense": breakdown(household_id, start, end, "expense", dimension, filters, limit),
    }


def _tags_for_range(household_id: int, start: str, end: str) -> dict[int, list[str]]:
    """``{transaction_id: [tag names]}`` for the rows in a range (one query)."""
    rows = db.query_all(
        f"""SELECT tt.transaction_id AS txn_id, g.name AS name
              FROM transaction_tags tt
              JOIN tags g ON g.id = tt.tag_id
              JOIN transactions t ON t.id = tt.transaction_id
             WHERE t.household_id = ? AND t.deleted_at IS NULL
               AND {spend.EFFECTIVE} BETWEEN ? AND ?""",
        (household_id, start, end))
    out: dict[int, list[str]] = {}
    for row in rows:
        out.setdefault(row["txn_id"], []).append(row["name"])
    return out


# ------------------------------------------------------------------ filter facets
def filter_options(household_id: int) -> dict:
    """Accounts, owners and tags for the filter popover, with their counts."""
    from . import networth
    accounts = [{"id": a["id"], "name": a.get("label") or a["name"]}
                for a in networth.list_accounts(household_id)]
    owners = [{"id": 0, "name": "Shared"}]
    for person in txledger.member_rows(household_id):
        owners.append({"id": int(person["id"]), "name": person["display_name"] or "Person"})
    tags = [dict(r) for r in db.query_all(
        "SELECT g.id, g.name, COUNT(tt.transaction_id) AS uses FROM tags g"
        " LEFT JOIN transaction_tags tt ON tt.tag_id = g.id"
        " WHERE g.household_id = ? GROUP BY g.id ORDER BY uses DESC, g.name", (household_id,))]
    return {"accounts": accounts, "owners": owners, "tags": tags}


def filter_labels(household_id: int, filters: dict) -> list[str]:
    """Human labels for the active filters, for the "Filters (2)" pill."""
    if not filters:
        return []
    options = filter_options(household_id)
    labels: list[str] = []
    account_ids = [int(x) for x in str(filters.get("account_id") or "").split(",") if x.isdigit()]
    names = {a["id"]: a["name"] for a in options["accounts"]}
    for account_id in account_ids:
        labels.append(names.get(account_id, "Account"))
    owner_ids = [int(x) for x in str(filters.get("owner") or "").split(",") if x.isdigit()]
    owners = {o["id"]: o["name"] for o in options["owners"]}
    for owner_id in owner_ids:
        labels.append(owners.get(owner_id, "Owner"))
    for tag in str(filters.get("tags") or "").split(","):
        if tag.strip():
            labels.append("#" + tag.strip())
    return labels


def period_shift(granularity: str, period: str, delta: int) -> tuple[str, int]:
    """Previous/next period key and the year it belongs to (arrow navigation)."""
    if granularity == "monthly":
        year, month = int(period[:4]), int(period[5:7])
        index = year * 12 + month - 1 + delta
        return f"{index // 12:04d}-{index % 12 + 1:02d}", index // 12
    if granularity == "quarterly":
        year, quarter = int(period[:4]), int(period[6])
        index = year * 4 + quarter - 1 + delta
        return f"{index // 4:04d}-Q{index % 4 + 1}", index // 4
    year = int(period[:4]) + delta
    return f"{year:04d}", year
