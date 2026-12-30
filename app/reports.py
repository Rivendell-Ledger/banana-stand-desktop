"""Reports: monthly summaries, category/merchant/group breakdown, top lists, trend."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from urllib.parse import urlencode

from . import budgets, cashflow, categories, db, money, spend

# The Display dropdown. "group" rolls each category up to its top-level parent.
DIMENSIONS = {
    "category": {"singular": "Category", "plural": "categories"},
    "merchant": {"singular": "Merchant", "plural": "merchants"},
    "group": {"singular": "Group", "plural": "groups"},
}
VIZ_TYPES = ("pie", "sankey", "treemap")
UNCATEGORIZED = "Uncategorized"


def _month_bounds(month: str) -> tuple[str, str]:
    year, mon = (int(x) for x in month.split("-"))
    return f"{month}-01", f"{month}-{calendar.monthrange(year, mon)[1]:02d}"


def _category_names(household_id: int) -> dict[int, dict]:
    """Every category, archived included: history keeps its real label."""
    return {c["id"]: c for c in categories.list_categories(household_id, include_archived=True)}


def _flow_by_category(household_id: int, start: str, end: str,
                      positive: bool = False) -> dict:
    """Money in or out per category: ``{id: {total, count}}``.

    Delegates to :mod:`app.spend`, the one canonical definition: kind decides
    the side, refunds net, splits attribute to their lines, pending and
    transfers stay out. ``None`` keys are uncategorised spend.
    """
    mode = "income" if positive else "expense"
    return {
        cat_id: {"total": bucket["cents"], "count": bucket["count"]}
        for cat_id, bucket in spend.category_totals(household_id, start, end, mode).items()
    }


def _merchant_totals(household_id: int, start: str, end: str,
                     positive: bool = False) -> dict[str, dict]:
    """Money in or out per merchant, keyed on the case-folded name."""
    mode = "income" if positive else "expense"
    return spend.merchant_totals(household_id, start, end, mode)


def _money_totals(household_id: int, start: str, end: str) -> tuple[int, int]:
    """(income, expense) for a period, from the canonical definition."""
    totals = spend.totals(household_id, start, end)
    return int(totals["income_cents"]), int(totals["expense_cents"])


def _root_categories(names: dict[int, dict]) -> dict[int, int]:
    """Map every category id to its top-level ancestor (itself when it is a root)."""
    out: dict[int, int] = {}
    for cat_id in names:
        seen = {cat_id}
        current = cat_id
        while True:
            parent = names.get(current, {}).get("parent_id")
            if not parent or parent not in names or parent in seen:
                break
            seen.add(parent)
            current = parent
        out[cat_id] = current
    return out


def valid_month(value: str | None) -> bool:
    try:
        year, mon = str(value).split("-")
        return 2000 <= int(year) <= 2100 and 1 <= int(mon) <= 12
    except (ValueError, TypeError):
        return False


def normalize_dimension(value: str | None) -> str:
    return value if value in DIMENSIONS else "category"


def normalize_viz(value: str | None) -> str:
    return value if value in VIZ_TYPES else "pie"


def normalize_mode(value: str | None) -> str:
    """Breakdown direction: money out (default) or money in."""
    return "income" if value == "income" else "expense"


PIE_SLICES = 8


def breakdown_pie(rows: list[dict]) -> list[dict]:
    """Pie segments for the breakdown card: biggest slices, long tail rolled into Other."""
    total = sum(r["spent_cents"] for r in rows) or 1
    slices = [dict(r) for r in rows[:PIE_SLICES]]
    tail = rows[PIE_SLICES:]
    if tail:
        spent = sum(r["spent_cents"] for r in tail)
        before = sum(r["prev_cents"] for r in tail)
        count = sum(r.get("count") or 0 for r in tail)
        slices.append({
            "name": "Other",
            "other": True,
            "spent_cents": spent,
            "prev_cents": before,
            "count": count,
            "delta_cents": spent - before,
            "delta_pct": ((spent - before) / before * 100) if before else None,
            "share_pct": spent / total * 100,
            "cls": 8,
        })
    running = 0.0
    out = []
    for index, row in enumerate(slices):
        row.setdefault("cls", index)
        row["share_pct"] = row["spent_cents"] / total * 100
        dash = round(row["share_pct"], 3)
        row["dash"] = dash
        row["rest"] = round(100 - dash, 3)
        row["offset"] = round(25 - running, 3)
        running += row["share_pct"]
        out.append(row)
    return out


def squarify(values: list[float], width: float = 100.0, height: float = 36.0) -> list[tuple]:
    """Squarified treemap rectangles, returned in the input order.

    The box is deliberately wide (100x36) because the chart is drawn across a card,
    not in a square; areas stay proportional whatever the box's aspect.
    """
    count = len(values)
    if count == 0:
        return []
    total = float(sum(values))
    if total <= 0:
        return [(0.0, 0.0, 0.0, 0.0) for _ in values]
    scale = (width * height) / total
    areas = [max(0.0, float(v)) * scale for v in values]
    rects: list[tuple | None] = [None] * count
    order = sorted(range(count), key=lambda i: -areas[i])
    x, y, w, h = 0.0, 0.0, float(width), float(height)

    def worst(row: list[int], side: float) -> float:
        size = sum(areas[i] for i in row)
        if size <= 0 or side <= 0:
            return float("inf")
        biggest = max(areas[i] for i in row)
        smallest = min(areas[i] for i in row)
        if smallest <= 0:
            return float("inf")
        return max((side * side * biggest) / (size * size),
                   (size * size) / (side * side * smallest))

    def place(row: list[int]) -> None:
        nonlocal x, y, w, h
        area = sum(areas[i] for i in row)
        if area <= 0:
            return
        if w >= h:
            col = area / h if h else 0.0
            cursor = y
            for i in row:
                height = (areas[i] / col) if col else 0.0
                rects[i] = (x, cursor, col, height)
                cursor += height
            x += col
            w -= col
        else:
            row_h = area / w if w else 0.0
            cursor = x
            for i in row:
                width_i = (areas[i] / row_h) if row_h else 0.0
                rects[i] = (cursor, y, width_i, row_h)
                cursor += width_i
            y += row_h
            h -= row_h

    row: list[int] = []
    for idx in order:
        side = min(w, h)
        if not row:
            row = [idx]
            continue
        if worst(row + [idx], side) <= worst(row, side):
            row.append(idx)
        else:
            place(row)
            row = [idx]
    if row:
        place(row)
    return [r if r is not None else (0.0, 0.0, 0.0, 0.0) for r in rects]


def treemap_rects(rows: list[dict]) -> list[dict]:
    """Attach percentage-space rectangles to pie slices for the treemap."""
    boxes = squarify([r["spent_cents"] for r in rows])
    out = []
    for row, (x, y, w, h) in zip(rows, boxes):
        item = dict(row)
        # The layout box is 100 x 36; the CSS box is 100% wide and taller, so
        # vertical values are converted to percent of the box or the map would
        # fill only 36% of its height.
        item["x"] = round(x, 4)
        item["y"] = round(y / 36 * 100, 4)
        item["w"] = round(w, 4)
        item["h"] = round(h / 36 * 100, 4)
        out.append(item)
    return out


def _with_deltas(rows: list[dict], previous_total, total_spent: int) -> list[dict]:
    for row in rows:
        before = previous_total(row)
        row["prev_cents"] = before
        row["delta_cents"] = row["spent_cents"] - before
        row["delta_pct"] = ((row["spent_cents"] - before) / before * 100) if before else None
    rows.sort(key=lambda r: -r["spent_cents"])
    total = total_spent or 1
    for row in rows:
        row["share_pct"] = row["spent_cents"] / total * 100
    for index, row in enumerate(rows):
        # Cycle the palette so neighbouring rows in the Sankey never share a colour;
        # slices past eight are rolled into Other anyway.
        row["cls"] = index % PIE_SLICES
    return rows


def _dimension_rows(household_id: int, month: str, dimension: str,
                    names: dict[int, dict], mode: str = "expense") -> tuple[list[dict], int]:
    """Rows for one Display selection: category, merchant or rolled-up group."""
    positive = mode == "income"
    start, end = _month_bounds(month)
    prev = budgets.shift_month(month, -1)
    prev_start, prev_end = _month_bounds(prev)
    current = _flow_by_category(household_id, start, end, positive)
    previous = _flow_by_category(household_id, prev_start, prev_end, positive)

    if dimension == "merchant":
        now = _merchant_totals(household_id, start, end, positive)
        before = _merchant_totals(household_id, prev_start, prev_end, positive)
        rows = [
            {"id": key, "name": value["name"], "count": value["count"],
             "spent_cents": value["cents"], "prev_cents": before.get(key, {}).get("cents", 0)}
            for key, value in now.items()
        ]
        rows = _with_deltas(rows, lambda r: r["prev_cents"], sum(r["spent_cents"] for r in rows))
        return rows, sum(r["spent_cents"] for r in rows)

    category_rows = []
    for cat_id, bucket in current.items():
        if cat_id is None:
            cat = {"name": UNCATEGORIZED, "kind": "expense"}
        else:
            # Archived categories keep their real name: history is not "Unknown".
            cat = names.get(cat_id) or {"name": "Deleted category", "kind": "expense"}
        if not positive and cat.get("kind") == "income":
            continue
        category_rows.append({
            "id": cat_id,
            "name": cat["name"],
            "archived": bool(cat.get("archived_at")),
            "count": bucket["count"],
            "spent_cents": bucket["total"],
            "prev_cents": previous.get(cat_id, {}).get("total", 0),
        })

    # The uncategorised bucket and a deleted category are not groups; keep them as-is.
    if dimension == "category" or positive:
        rows = _with_deltas(category_rows, lambda r: r["prev_cents"],
                            sum(r["spent_cents"] for r in category_rows))
        return rows, sum(r["spent_cents"] for r in rows)

    # Group: roll each category row into its top-level ancestor.
    roots = _root_categories(names)
    rolled: dict[int, dict] = {}
    for row in category_rows:
        root = roots.get(row["id"], row["id"])
        bucket = rolled.setdefault(root, {
            "id": root,
            "name": names.get(root, {}).get("name", row["name"]),
            "count": 0,
            "spent_cents": 0,
            "prev_cents": 0,
        })
        bucket["count"] += row["count"] or 0
        bucket["spent_cents"] += row["spent_cents"]
        bucket["prev_cents"] += row["prev_cents"] or 0
    rows = list(rolled.values())
    rows = _with_deltas(rows, lambda r: r["prev_cents"], sum(r["spent_cents"] for r in rows))
    return rows, sum(r["spent_cents"] for r in rows)


def month_summary(household_id: int, month: str, group: str = "category",
                  viz: str = "pie", mode: str = "expense") -> dict:
    if not valid_month(month):
        month = budgets.month_key()
    dimension = normalize_dimension(group)
    viz = normalize_viz(viz)
    mode = normalize_mode(mode)
    positive = mode == "income"
    start, end = _month_bounds(month)
    prev = budgets.shift_month(month, -1)
    names = _category_names(household_id)

    counted = spend.between(household_id, start, end)
    money_totals = spend.totals_from_rows(counted)
    income, expense = int(money_totals["income_cents"]), int(money_totals["expense_cents"])

    rows, total_spent = _dimension_rows(household_id, month, dimension, names, mode)
    # Every breakdown line links to the transactions behind it, same month and side.
    link_key = {"category": "category_id", "merchant": "merchant", "group": "group_id"}[dimension]
    for row in rows:
        row["href"] = "/transactions?" + urlencode({
            link_key: row["name"] if dimension == "merchant" else row["id"],
            "from": start, "to": end, "kind": "income" if positive else "expense",
        })
    pie = breakdown_pie(rows)
    if viz == "treemap":
        pie = treemap_rects(pie)
    if viz == "sankey":
        # Income mode fans the month's income into its own buckets; there is no
        # "unspent"/"from savings" leg because both sides are the same total.
        flow = sankey(month, dimension, rows, int(income), int(income) if positive else abs(int(expense)))
    else:
        flow = None
    other_rows = [dict(r) for r in rows[PIE_SLICES:]]

    flow_rows = ([r for r in counted if r["kind"] != "income"] if not positive
                 else [r for r in counted if r["kind"] == "income"])
    flow_count = len(flow_rows)
    signed = [r for r in flow_rows if (r["amount_cents"] > 0 if positive else r["amount_cents"] < 0)]
    largest = min(signed, key=lambda r: r["amount_cents"]) if not positive and signed else (
        max(signed, key=lambda r: r["amount_cents"]) if signed else None)

    top = [dict(r) for r in rows[:10]]

    return {
        "month": month,
        "label": budgets.month_label(month),
        "prev": prev,
        "next": budgets.shift_month(month, 1),
        "start": start,
        "end": end,
        "income_cents": int(income),
        "expense_cents": int(expense),
        "net_cents": int(income) - int(expense),
        "rows": rows,
        "pie": pie,
        "sankey": flow,
        "other_rows": other_rows,
        "pie_total_cents": total_spent,
        "top": top,
        "dimension": dimension,
        "group": dimension,
        "viz": viz,
        "dim_singular": DIMENSIONS[dimension]["singular"],
        "dim_plural": DIMENSIONS[dimension]["plural"],
        "mode": mode,
        "flow_label": "Income" if positive else "Expenses",
        "flow_title": "Income" if positive else "Spending",
        "flow_noun": "income" if positive else "spent",
        "flow_count": int(flow_count),
        "spend_count": int(flow_count),
        "avg_cents": ((int(income) if positive else abs(int(expense))) // int(flow_count)) if flow_count else 0,
        "largest": (
            {
                "name": largest["merchant"] or "Unknown",
                "amount_cents": abs(int(largest["amount_cents"])),
                "on": largest["effective_on"],
                "on_label": date.fromisoformat(largest["effective_on"]).strftime("%m/%d"),
            }
            if largest else None
        ),
        "txn_count": db.query_one(
            f"""SELECT COUNT(*) AS n FROM transactions t WHERE t.household_id = ?
                  AND {spend.EFFECTIVE} BETWEEN ? AND ? AND t.deleted_at IS NULL""",
            (household_id, start, end),
        )["n"],
    }


SANKY_USES = 10


def _short_label(text: str, limit: int = 24) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def sankey(month: str, dimension: str, rows: list[dict],
           income_cents: int, expense_cents: int) -> dict | None:
    """Income on the left fanning out into how the month was used.

    The right column is the Display dimension (plus Other, Uncategorized when some
    spend has no category, and Unspent). There is no terminal total node — the
    question this chart answers is where the income went, not what it summed to.
    ``From savings`` appears on the left only when spending ran past income.
    """
    uses = []
    for index, row in enumerate(rows[:SANKY_USES]):
        uses.append({"key": f"u{index}", "label": row["name"], "value": row["spent_cents"],
                     "cls": row.get("cls")})
    tail = rows[SANKY_USES:]
    if tail:
        uses.append({"key": "other", "label": f"Other ({len(tail)})",
                     "value": sum(row["spent_cents"] for row in tail), "cls": 8})
    covered = sum(node["value"] for node in uses)
    if expense_cents > covered:
        uses.append({"key": "uncat", "label": "Uncategorized",
                     "value": expense_cents - covered, "cls": 8})
    unspent = max(0, income_cents - expense_cents)
    if unspent:
        uses.append({"key": "unspent", "label": "Unspent", "value": unspent,
                     "cls": None, "tone": "unspent"})
    deficit = max(0, expense_cents - income_cents)
    total = max(income_cents, expense_cents)
    if total <= 0 or not uses:
        return None

    left = []
    if income_cents > 0:
        left.append({"key": "income", "label": "Income", "value": income_cents, "tone": "income"})
    if deficit:
        left.append({"key": "savings", "label": "From savings", "value": deficit, "tone": "savings"})
    if not left:
        return None

    width, height = 760, 380
    node_w, gap = 14, 9
    # The gutter is only as wide as the longest left-hand label, so the flow starts
    # near the card's left edge instead of floating in the middle on a phone.
    for node in left:
        node["label"] = _short_label(node["label"], 20)
    left_pad = min(150, max(44, max(len(node["label"]) for node in left) * 6.0 + 10))
    right_pad = 150
    x_left = round(left_pad, 1)
    x_right = width - right_pad - node_w

    scale = (height - gap * (max(len(left), len(uses)) - 1)) / total
    # A 1.5px floor on tiny nodes can push a column past the box; shrink until both fit.
    for _ in range(4):
        tallest = max(
            sum(max(1.5, node["value"] * scale) for node in left) + gap * (len(left) - 1),
            sum(max(1.5, node["value"] * scale) for node in uses) + gap * (len(uses) - 1),
        )
        if tallest <= height:
            break
        scale *= (height - 2) / tallest

    def place(nodes: list[dict], x: float, side: str, limit: int) -> None:
        column_height = sum(max(1.5, node["value"] * scale) for node in nodes) + gap * (len(nodes) - 1)
        y = (height - column_height) / 2
        for node in nodes:
            node["x"] = x
            node["w"] = node_w
            node["y"] = round(y, 2)
            node["h"] = round(max(1.5, node["value"] * scale), 2)
            node["share_pct"] = node["value"] / total * 100
            node["side"] = side
            node["label"] = _short_label(node["label"], limit)
            y += node["h"] + gap

    place(left, x_left, "left", 20)
    place(uses, x_right, "right", 24)

    position = {node["key"]: node for node in left + uses}
    links: list[tuple] = []
    if deficit:
        for node in uses:
            share = round(node["value"] * income_cents / total) if income_cents else 0
            if share:
                links.append(("income", node["key"], share))
            rest = node["value"] - share
            if rest:
                links.append(("savings", node["key"], rest))
    else:
        for node in uses:
            links.append(("income", node["key"], node["value"]))
    links = [link for link in links if link[2] > 0]

    out_cursor = {key: node["y"] for key, node in position.items()}
    in_cursor = {key: node["y"] for key, node in position.items()}
    out_links = []
    for src_key, dst_key, cents in sorted(
            links, key=lambda link: (position[link[1]]["y"], position[link[0]]["y"])):
        source, target = position[src_key], position[dst_key]
        thickness = max(0.8, cents * scale)
        y0, y1 = out_cursor[src_key], in_cursor[dst_key]
        out_cursor[src_key] += thickness
        in_cursor[dst_key] += thickness
        x0 = source["x"] + node_w
        x1 = target["x"]
        mid = (x0 + x1) / 2
        out_links.append({
            "d": (f"M{x0:.1f},{y0:.1f} C{mid:.1f},{y0:.1f} {mid:.1f},{y1:.1f} {x1:.1f},{y1:.1f} "
                  f"L{x1:.1f},{y1 + thickness:.1f} C{mid:.1f},{y1 + thickness:.1f} "
                  f"{mid:.1f},{y0 + thickness:.1f} {x0:.1f},{y0 + thickness:.1f} Z"),
            "cls": target.get("cls"),
            "tone": target.get("tone"),
            "title": f"{source['label']} → {target['label']} · {money.format_money(int(cents))}",
        })

    def clean(nodes: list[dict]) -> list[dict]:
        return [{k: v for k, v in node.items() if k != "key"} for node in nodes]

    return {
        "nodes": clean(left) + clean(uses),
        "links": out_links,
        "width": width,
        "height": height,
        "total_cents": total,
    }


def trend(household_id: int, months: int = 12) -> list[dict]:
    current = budgets.month_key()
    keys = [budgets.shift_month(current, -i) for i in range(months - 1, -1, -1)]
    start = keys[0] + "-01"
    end = _month_bounds(keys[-1])[1]
    by_month = spend.monthly_totals(household_id, start, end)
    out = []
    for key in keys:
        row = by_month.get(key)
        income = int(row["income_cents"]) if row else 0
        expense = int(row["expense_cents"]) if row else 0
        out.append({
            "month": key,
            "label": date.fromisoformat(key + "-01").strftime("%b"),
            "full_label": budgets.month_label(key),
            "income_cents": income,
            "expense_cents": expense,
            "net_cents": income - expense,
        })
    return out


def export_rows(household_id: int, start: str, end: str) -> list[dict]:
    """The report's own row set, one row per split line, category names resolved.

    The CSV is the report in a file: same exclusions, same kind split, same
    refund netting. A split transaction exports as its lines (the parent has no
    category to print), each marked so the file can still be joined to the
    ledger.
    """
    names = _category_names(household_id)
    out = []
    for row in spend.between(household_id, start, end):
        cat_id = row["category_id"]
        if cat_id is None:
            category = UNCATEGORIZED
        else:
            category = (names.get(cat_id) or {}).get("name") or "Deleted category"
        out.append({
            "effective_on": row["effective_on"],
            "posted_on": row["posted_on"],
            "authorized_on": row["authorized_on"],
            "merchant": row["merchant"],
            "amount_cents": int(row["amount_cents"]),
            "category": category,
            "account": row["account_name"],
            "notes": row["note"],
            "kind": row["kind"],
            "is_split": bool(row["is_split"]),
            "txn_id": row["txn_id"],
        })
    # Effective date first, so the file reads in the order the month happened; the
    # posted date travels beside it because a bank statement is filed by that one.
    out.sort(key=lambda r: (r["effective_on"] or r["posted_on"], r["txn_id"]))
    return out


def trend_scale(max_cents: int, ticks: int = 3) -> dict:
    """Y-axis for the 12-month bars: a friendly top plus evenly spaced gridlines.

    Returns the top in cents (the bars divide by it) and tick labels from 0 upward.
    """
    step = money.nice_step(max(1, int(max_cents)) / ticks)
    return {
        "top_cents": step * ticks,
        "ticks": [
            {"pct": round(i / ticks * 100, 1), "label": money.axis_label(i * step)}
            for i in range(ticks + 1)
        ],
    }


# ================================================================== P3: the report workspace
#
# Everything below reads `app/spend.py` (through `cashflow.rows_between`, which is the
# ledger's own predicate), so a range's income and expenses are the same two numbers the
# Dashboard, the ledger's summary, Cash Flow and the Budget header print.
RANGE_PRESETS = (
    ("this_month", "This month"),
    ("last_month", "Last month"),
    ("last_30", "Last 30 days"),
    ("last_90", "Last 90 days"),
    ("ytd", "Year to date"),
    ("last_year", "Last year"),
    ("all", "All time"),
)
RANGE_KEYS = {key for key, _ in RANGE_PRESETS}
VIEWS = (
    ("donut", "Donut"),
    ("bars", "Bars"),
    ("line", "Line over time"),
    ("table", "Table"),
    # The treemap is the pre-P3 `viz=treemap` URL; the geometry is the same squarify
    # that has always drawn it, so keeping it costs nothing and removes no feature.
    ("treemap", "Treemap"),
)
TABS = (
    ("cashflow", "Cash flow"),
    ("spending", "Spending"),
    ("income", "Income"),
)
DIMENSION_LABELS = {
    "category": ("Category", "categories"),
    "group": ("Group", "groups"),
    "merchant": ("Merchant", "merchants"),
    "tag": ("Tag", "tags"),
    "account": ("Account", "accounts"),
}


def normalize_tab(value: str | None, mode: str | None = None) -> str:
    """The tab a URL asks for. `flow=income` keeps every pre-P3 link working."""
    text = str(value or "").lower()
    if text in {"cashflow", "cash-flow", "sankey"}:
        return "cashflow"
    if text in {"spending", "expense"}:
        return "spending"
    if text == "income":
        return "income"
    if mode == "income":
        return "income"
    return "cashflow"


def normalize_view(value: str | None) -> str:
    return value if value in {key for key, _ in VIEWS} else "donut"


def _ledger_start(household_id: int) -> str | None:
    row = db.query_one(
        f"SELECT MIN({spend.EFFECTIVE}) AS d FROM transactions t"
        " WHERE t.household_id = ? AND t.deleted_at IS NULL", (household_id,))
    return row["d"] if row and row["d"] else None


def resolve_range(household_id: int, params, today: date | None = None) -> dict:
    """The report's date range: presets, a custom pair, or the old `?month=YYYY-MM`.

    The previous period is the same length immediately before the range, which is what
    the comparison column reads. Nothing is invented for a range the ledger cannot cover:
    an "all time" report starts on the first row the household has.
    """
    today = today or db.local_today()
    start_q = str(params.get("from") or "").strip()
    end_q = str(params.get("to") or "").strip()
    key = str(params.get("range") or "").strip()
    month = str(params.get("month") or "").strip()

    def iso_ok(text: str) -> bool:
        try:
            date.fromisoformat(text)
            return True
        except ValueError:
            return False

    if start_q and iso_ok(start_q):
        start = start_q
        end = end_q if iso_ok(end_q) else today.isoformat()
        if end < start:
            start, end = end, start
        key, label = "custom", f"{date.fromisoformat(start):%b} {date.fromisoformat(start).day}, {start[:4]} – {date.fromisoformat(end):%b} {date.fromisoformat(end).day}, {end[:4]}"
    elif key == "custom" and iso_ok(end_q):
        end = end_q
        start = _ledger_start(household_id) or end
        key, label = "custom", "Custom range"
    elif budgets.is_month(month):
        # The strict YYYY-MM form: `2026-1` is a typo, not a month, and must fall back
        # instead of reaching date() with a half-built string.
        start, end = _month_bounds(month)
        key, label = "month", budgets.month_label(month)
    elif key in RANGE_KEYS and key not in {"this_month", "custom"}:
        label = dict(RANGE_PRESETS)[key]
        if key == "last_month":
            prev = budgets.shift_month(budgets.month_key(today), -1)
            start, end = _month_bounds(prev)
            label = budgets.month_label(prev)
        elif key == "last_30":
            start, end = (today - timedelta(days=29)).isoformat(), today.isoformat()
        elif key == "last_90":
            start, end = (today - timedelta(days=89)).isoformat(), today.isoformat()
        elif key == "ytd":
            start, end = f"{today.year:04d}-01-01", today.isoformat()
        elif key == "last_year":
            start = f"{today.year - 1:04d}-01-01"
            end = f"{today.year - 1:04d}-12-31"
            label = str(today.year - 1)
        else:  # all
            start = _ledger_start(household_id) or today.replace(day=1).isoformat()
            end = today.isoformat()
    else:
        start, end = _month_bounds(budgets.month_key(today))
        key, label = "this_month", "This month"

    span = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    prev_end = date.fromisoformat(start) - timedelta(days=1)
    prev_start = prev_end - timedelta(days=max(0, span - 1))
    return {
        "key": key,
        "label": label,
        "start": start,
        "end": end,
        "days": span,
        "prev_start": prev_start.isoformat(),
        "prev_end": prev_end.isoformat(),
        "prev_label": f"{prev_start:%b} {prev_start.day} – {prev_end:%b} {prev_end.day}",
        "presets": [{"key": k, "label": v, "active": k == key} for k, v in RANGE_PRESETS],
        "query": urlencode({"range": key, "from": start, "to": end}),
    }


def _pct(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator * 100, 1) if denominator else None


def report_totals(household_id: int, start: str, end: str, filters: dict | None = None) -> dict:
    rows = cashflow.rows_between(household_id, start, end, filters)
    totals = spend.totals_from_rows(rows)
    income, expense = int(totals["income_cents"]), int(totals["expense_cents"])
    return {
        "income_cents": income,
        "expense_cents": expense,
        "net_cents": income - expense,
        "savings_rate": _pct(income - expense, income),
        "count": int(totals["count"]),
        "income_count": int(totals["income_count"]),
        "expense_count": int(totals["expense_count"]),
    }


def compare(now: int, before: int, up_is_good: bool = False) -> dict:
    """A delta pill: the change, and whether that change is good news."""
    delta = now - before
    pct = ((now - before) / before * 100) if before else None
    tone = "flat"
    if before:
        tone = "pos" if (delta > 0) == up_is_good else ("neg" if delta else "flat")
    return {"delta_cents": delta, "delta_pct": round(pct, 1) if pct is not None else None,
            "tone": tone, "before_cents": before}


def dimension_view(household_id: int, start: str, end: str, side: str, dimension: str,
                   filters: dict | None = None, prev: tuple[str, str] | None = None,
                   limit: int = 0) -> dict:
    """Rows for one side and one dimension, with the previous period beside them."""
    current = cashflow.breakdown(household_id, start, end, side, dimension, filters, limit)
    before = {}
    if prev:
        previous = cashflow.breakdown(household_id, prev[0], prev[1], side, dimension, filters, limit)
        before_breakdown = previous["rows"]
        before = {row["key"]: int(row["cents"]) for row in before_breakdown}
    for row in current["rows"]:
        row["before_cents"] = before.get(row["key"], 0)
        row["compare"] = compare(int(row["cents"]), row["before_cents"],
                                 up_is_good=(side == "income"))
    total_before = sum(before.values()) if dimension != "tag" else None
    return {
        **current,
        "before_total_cents": total_before,
        "compare_total": (compare(current["total_cents"], int(total_before),
                                  up_is_good=(side == "income"))
                          if total_before is not None else None),
        "overlapping": dimension == "tag",
    }


def line_series(household_id: int, start: str, end: str, side: str, dimension: str,
                filters: dict | None = None, limit: int = 5) -> dict:
    """The Line-over-time view: the top dimensions as series across the range's months.

    Buckets are calendar months clipped to the range, so a report for one month still
    draws one point rather than an invented curve.
    """
    buckets: list[str] = []
    cursor = date.fromisoformat(start).replace(day=1)
    last = date.fromisoformat(end)
    while cursor <= last:
        buckets.append(f"{cursor.year:04d}-{cursor.month:02d}")
        cursor = (cursor.replace(day=28) + timedelta(days=5)).replace(day=1)
    if not buckets:
        buckets = [start[:7]]

    names, roots = cashflow._category_index(household_id)
    tag_map = cashflow._tags_for_range(household_id, start, end) if dimension == "tag" else {}
    totals: dict[str, int] = {}
    cells: dict[tuple[str, str], int] = {}
    labels: dict[str, str] = {}
    for row in cashflow.rows_between(household_id, start, end, filters):
        if (row["kind"] == "income") != (side == "income"):
            continue
        cents = int(row["amount_cents"])
        amount = cents if side == "income" else -cents
        bucket = (row["effective_on"] or "")[:7]
        cat = names.get(row["category_id"]) if row["category_id"] is not None else None
        if dimension == "merchant":
            key = (row["merchant"] or "").strip().lower() or "no-merchant"
            label = (row["merchant"] or "").strip() or "No merchant"
        elif dimension == "group":
            root = roots.get(row["category_id"], row["category_id"]) if row["category_id"] else None
            key = f"g:{root}"
            label = (names.get(root) or {}).get("name") or (cat or {}).get("name") or "Other"
        elif dimension == "account":
            key = f"a:{row['account_id']}"
            label = row["account_name"] or "Account"
        elif dimension == "tag":
            label = (tag_map.get(row["txn_id"]) or ["No tag"])[0]
            key = "t:" + label.lower()
        else:
            key = f"c:{row['category_id']}"
            label = (cat or {}).get("name") or "Uncategorized"
        labels[key] = label
        totals[key] = totals.get(key, 0) + amount
        cells[(bucket, key)] = cells.get((bucket, key), 0) + amount

    ranked = sorted(totals, key=lambda k: -totals[k])
    keep, tail = ranked[:limit], ranked[limit:]
    series = []
    for index, key in enumerate(keep):
        values = [cells.get((b, key), 0) for b in buckets]
        series.append({"key": key, "name": labels[key], "cls": index % 8,
                       "values": [round(v / 100, 2) for v in values], "total_cents": totals[key]})
    if tail:
        values = [sum(cells.get((b, key), 0) for key in tail) for b in buckets]
        series.append({"key": "other", "name": f"Other ({len(tail)})", "cls": 8,
                       "values": [round(v / 100, 2) for v in values],
                       "total_cents": sum(totals[key] for key in tail)})

    peak = max([max(abs(v) for v in s["values"]) for s in series] + [1.0])
    width, height, pad = 720, 220, 26
    step = (width - pad * 2) / max(1, len(buckets) - 1)
    for item in series:
        points = []
        for index, value in enumerate(item["values"]):
            x = pad + index * step
            y = height - pad - (value / peak) * (height - pad * 2)
            points.append(f"{x:.1f},{y:.1f}")
        item["points"] = " ".join(points)
    return {
        "labels": [{"x": round(pad + i * step, 1),
                    "text": date.fromisoformat(b + "-01").strftime("%b")}
                   for i, b in enumerate(buckets)],
        "months": buckets,
        "series": series,
        "width": width, "height": height, "pad": pad,
        "peak": peak,
    }


# ------------------------------------------------------------------ the Sankey
SANKET_NODES = 9


def _sankey_columns(income_rows: list[dict], expense_groups: list[dict],
                    expense_categories: list[dict], depth: str) -> tuple[list[list[dict]], list[tuple]]:
    """Build the four columns and the links between them.

    Column 0 is where the income came from, column 1 the month's income, column 2 the
    expense groups and — when the depth is "category" — column 3 the categories inside
    those groups. A single-node column is the honest shape of a one-income household.
    """
    sources = [{"key": f"src{index}", "label": row["name"], "value": int(row["cents"]),
                "cls": index % 8, "href": row.get("href", "")}
               for index, row in enumerate(income_rows[:SANKET_NODES])]
    tail = income_rows[SANKET_NODES:]
    if tail:
        sources.append({"key": "srcother", "label": f"Other ({len(tail)})",
                        "value": sum(int(r["cents"]) for r in tail), "cls": 8, "href": ""})
    income_total = sum(int(r["cents"]) for r in income_rows)
    nodes_income = [{"key": "income", "label": "Income", "value": income_total, "tone": "income"}]

    groups = [{"key": f"grp{index}", "label": row["name"], "value": int(row["cents"]),
               "cls": index % 8, "tone": None, "href": row.get("href", "")}
              for index, row in enumerate(expense_groups[:SANKET_NODES])]
    group_tail = expense_groups[SANKET_NODES:]
    if group_tail:
        groups.append({"key": "grpother", "label": f"Other ({len(group_tail)})",
                       "value": sum(int(r["cents"]) for r in group_tail), "cls": 8, "href": ""})

    cat_nodes: list[dict] = []
    links: list[tuple] = []
    top_groups = expense_groups[:SANKET_NODES]
    # Group rows carry their own bucket key (`g:<root>`), and a category row states the
    # bucket it belongs to — so the parent link never depends on a display label matching.
    group_keys = {row["key"]: f"grp{index}" for index, row in enumerate(top_groups)}
    other_key = "grpother" if group_tail else None
    if depth == "category":
        # A category gets its own block only when it is big enough to carry a label;
        # everything smaller is folded into its group's "Other". Eighteen unlabelled
        # slivers read as confetti and say less than one honest Other row.
        floor = max(1, int(sum(int(r["cents"]) for r in expense_categories) * 0.02))
        order_of = {row["key"]: index for index, row in enumerate(expense_groups)}

        def parent_of(row: dict) -> str | None:
            """The block this category hangs from, or None when there is none to hang from."""
            key = group_keys.get(row.get("parent_key") or "")
            if key:
                return key
            # A category whose group has no block of its own belongs to that group's
            # "Other (n)" block. With no such block it has no parent and is left out —
            # drawing it would put a node under nothing and count it twice.
            return other_key

        # Group the children under their parent: a column ordered by value alone makes
        # every ribbon cross every other one, which is unreadable even when it is right.
        kept = [row for row in expense_categories
                if int(row["cents"]) >= floor and parent_of(row) is not None]
        kept.sort(key=lambda row: (order_of.get(row.get("parent_key") or "", 99),
                                   -int(row["cents"])))
        kept = kept[:SANKET_NODES + 2]
        for index, row in enumerate(kept):
            key = f"cat{index}"
            cat_nodes.append({"key": key, "label": row["name"], "value": int(row["cents"]),
                              "cls": index % 8, "href": row.get("href", "")})
            parent = parent_of(row)
            if parent:
                links.append((parent, key, int(row["cents"])))
        expense_categories = kept
    expense_total = sum(int(r["cents"]) for r in expense_groups)
    spent = expense_total
    if spent < income_total:
        groups.append({"key": "unspent", "label": "Unspent", "value": income_total - spent,
                       "cls": None, "tone": "unspent", "href": ""})
    columns = [sources, nodes_income, groups]
    if depth == "category" and cat_nodes:
        columns.append(cat_nodes)
        # Whatever is left in a block after its category nodes (a hidden category, or a
        # row below the label floor) is one honest "Other" node, so the column adds up to
        # the group column instead of quietly losing money.
        covered: dict = {}
        for row in expense_categories:
            parent = parent_of(row)
            if parent:
                covered[parent] = covered.get(parent, 0) + int(row["cents"])
        blocks = [(f"grp{index}", int(row["cents"])) for index, row in enumerate(top_groups)]
        if other_key:
            blocks.append((other_key, sum(int(r["cents"]) for r in group_tail)))
        for block_key, block_total in blocks:
            rest = block_total - covered.get(block_key, 0)
            if rest > 0:
                key = f"rest{block_key}"
                cat_nodes.append({"key": key, "label": "Other", "value": rest, "cls": 8, "href": ""})
                links.append((block_key, key, rest))
    return columns, links


def sankey_flow(household_id: int, start: str, end: str, depth: str = "category",
                filters: dict | None = None, width: int = 880, height: int = 420) -> dict:
    """Income sources → Income → category groups → categories, as real geometry."""
    try:
        income = cashflow.breakdown(household_id, start, end, "income", "category", filters,
                                    SANKET_NODES + 1)
        groups = cashflow.breakdown(household_id, start, end, "expense", "group", filters,
                                    SANKET_NODES + 1)
        cats = (cashflow.breakdown(household_id, start, end, "expense", "category", filters,
                                   SANKET_NODES * 2 + 1)
                if depth == "category" else {"rows": []})
    except Exception:  # a broken range must not 500 the page
        return {"nodes": [], "links": [], "columns": [], "total_cents": 0,
                "width": width, "height": height, "depth": depth}

    columns, links = _sankey_columns(income["rows"], groups["rows"], cats["rows"], depth)
    income_total = sum(int(r["cents"]) for r in income["rows"])
    expense_total = sum(int(r["cents"]) for r in groups["rows"])
    if income_total <= 0 and expense_total <= 0:
        return {"nodes": [], "links": [], "columns": [], "total_cents": 0,
                "width": width, "height": height, "depth": depth,
                "income_cents": income_total, "expense_cents": expense_total}

    # Every column has to carry the same total or the ribbons would not close: the
    # income column is padded with "From savings" when spending ran past it.
    deficit = max(0, expense_total - income_total)
    if deficit:
        columns[0].append({"key": "savings", "label": "From savings", "value": deficit,
                           "tone": "savings", "cls": None, "href": ""})
        columns[1][0]["value"] = expense_total
    # One link per source, including "From savings": it is already a member of columns[0],
    # so appending it here as well drew its ribbon twice — the second copy started where
    # the first ended and ran past the node's bottom, below the chart.
    for node in columns[0]:
        links.append((node["key"], "income", int(node["value"])))
    for node in columns[2]:
        links.append(("income", node["key"], int(node["value"])))

    # The balance is measured on the two columns that always carry the whole flow: the
    # sources (income + "From savings") and the uses (groups + "Unspent"). The category
    # column is a further split of the groups, so it can be smaller by exactly the
    # unspent money — which is not a leak, it is the point of the chart.
    total = max(sum(int(n["value"]) for n in columns[0]),
                sum(int(n["value"]) for n in columns[1]),
                sum(int(n["value"]) for n in columns[2]))
    gap = 8
    node_w = 13
    # Left and right gutters are as wide as their longest label, so the flow starts at
    # the card's edge instead of floating in the middle on a phone.
    def gutter(nodes: list[dict]) -> float:
        return min(150.0, max(38.0, max((len(n["label"]) for n in nodes), default=4) * 6.2 + 12))

    gutters = [gutter(columns[0]), 24.0, gutter(columns[2]),
               gutter(columns[3]) if len(columns) > 3 else 0.0]
    usable = width - node_w * len(columns) - (gutters[0] + gutters[-1])
    step = usable / max(1, len(columns) - 1)
    x_positions = [gutters[0]]
    for index in range(1, len(columns)):
        x_positions.append(x_positions[index - 1] + node_w + step)

    scale = (height - gap * (max(len(c) for c in columns) - 1)) / max(1, total)
    for _ in range(4):
        tallest = max(sum(max(1.5, n["value"] * scale) for n in column)
                      + gap * (len(column) - 1) for column in columns)
        if tallest <= height:
            break
        scale *= (height - 2) / tallest

    position: dict[str, dict] = {}
    for index, column in enumerate(columns):
        column_height = sum(max(1.5, n["value"] * scale) for n in column) + gap * (len(column) - 1)
        y = (height - column_height) / 2
        for node in column:
            node["x"] = round(x_positions[index], 1)
            node["w"] = node_w
            node["y"] = round(y, 2)
            node["h"] = round(max(1.5, node["value"] * scale), 2)
            node["col"] = index
            node["share_pct"] = round(node["value"] / total * 100, 1) if total else 0
            node["label_left"] = index >= len(columns) - 1
            position[node["key"]] = node
            y += node["h"] + gap

    out_cursor = {key: node["y"] for key, node in position.items()}
    in_cursor = {key: node["y"] for key, node in position.items()}
    links = [link for link in links if link[2] > 0 and link[0] in position and link[1] in position]
    ribbons = []
    for source_key, target_key, cents in sorted(
            links, key=lambda link: (position[link[1]]["y"], position[link[0]]["y"])):
        source, target = position[source_key], position[target_key]
        thickness = max(0.7, cents * scale)
        y0, y1 = out_cursor[source_key], in_cursor[target_key]
        out_cursor[source_key] += thickness
        in_cursor[target_key] += thickness
        x0 = source["x"] + node_w
        x1 = target["x"]
        mid = (x0 + x1) / 2
        ribbons.append({
            "d": (f"M{x0:.1f},{y0:.1f} C{mid:.1f},{y0:.1f} {mid:.1f},{y1:.1f} {x1:.1f},{y1:.1f}"
                  f" L{x1:.1f},{y1 + thickness:.1f} C{mid:.1f},{y1 + thickness:.1f}"
                  f" {mid:.1f},{y0 + thickness:.1f} {x0:.1f},{y0 + thickness:.1f} Z"),
            "cls": target.get("cls"), "tone": target.get("tone"),
            "src": source["label"], "dst": target["label"],
            "href": target.get("href") or "",
            "title": f"{source['label']} → {target['label']} · {money.format_money(int(cents))}",
        })

    def clean(column: list[dict]) -> list[dict]:
        out = []
        for node in column:
            item = {k: v for k, v in node.items() if k != "key"}
            item["label_x"] = (node["x"] - 7) if (node.get("col") == len(columns) - 1) else (node["x"] + node_w + 7)
            item["anchor"] = "end" if node.get("col") == len(columns) - 1 else "start"
            item["show_label"] = node["h"] >= 13
            out.append(item)
        return out

    return {
        "columns": [clean(column) for column in columns],
        "nodes": [node for column in columns for node in clean(column)],
        "links": ribbons,
        "width": width, "height": height,
        "depth": depth,
        "total_cents": total,
        "income_cents": income_total,
        "expense_cents": expense_total,
        "deficit_cents": deficit,
        "left_cents": sum(int(n["value"]) for n in columns[0]),
        "right_cents": sum(int(n["value"]) for n in columns[2]),
        "category_cents": (sum(int(n["value"]) for n in columns[3])
                           if len(columns) > 3 else None),
    }


def sankey_svg(flow: dict, title: str = "Cash flow") -> str:
    """A standalone SVG of a Sankey, for the download link (no template, no JS)."""
    if not flow or not flow.get("links"):
        return f'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="80"><text x="12" y="44">{title}: no data</text></svg>'
    from html import escape
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{flow["width"]}" height="{flow["height"]}"'
             f' viewBox="0 0 {flow["width"]} {flow["height"]}" role="img">',
             f"<title>{escape(title)}</title>"]
    for link in flow["links"]:
        parts.append(f'<path d="{link["d"]}" fill="#8a8f98" fill-opacity="0.45"><title>'
                     f'{escape(link["title"])}</title></path>')
    for node in flow["nodes"]:
        parts.append(f'<rect x="{node["x"]}" y="{node["y"]}" width="{node["w"]}" height="{node["h"]}"'
                     f' rx="2" fill="#c9a227"><title>{escape(node["label"])}</title></rect>')
        if node.get("show_label"):
            parts.append(f'<text x="{node["label_x"]}" y="{node["y"] + node["h"] / 2 + 3.5:.1f}"'
                         f' text-anchor="{node["anchor"]}" font-family="sans-serif" font-size="11"'
                         f' fill="#333">{escape(node["label"])}</text>')
    parts.append("</svg>")
    return "".join(parts)


# ------------------------------------------------------------------ saved reports
def list_saved(household_id: int) -> list[dict]:
    rows = db.query_all(
        "SELECT id, name, query, created_at, updated_at FROM saved_reports"
        " WHERE household_id = ? ORDER BY name COLLATE NOCASE", (household_id,))
    return [dict(r) for r in rows]


def save_report(household_id: int, name: str, query: str, user_id: int | None = None) -> int:
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("A saved report needs a name.")
    now = db.utcnow()
    return db.execute(
        "INSERT INTO saved_reports(household_id, user_id, name, query, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)", (household_id, user_id, name, query or "", now, now))


def rename_report(household_id: int, report_id: int, name: str) -> bool:
    name = (name or "").strip()[:60]
    if not name:
        raise ValueError("A saved report needs a name.")
    row = db.query_one("SELECT id FROM saved_reports WHERE id = ? AND household_id = ?",
                       (int(report_id), household_id))
    if row is None:
        return False
    db.execute("UPDATE saved_reports SET name = ?, updated_at = ? WHERE id = ? AND household_id = ?",
               (name, db.utcnow(), int(report_id), household_id))
    return True


def delete_report(household_id: int, report_id: int) -> bool:
    row = db.query_one("SELECT id FROM saved_reports WHERE id = ? AND household_id = ?",
                       (int(report_id), household_id))
    if row is None:
        return False
    db.execute("DELETE FROM saved_reports WHERE id = ? AND household_id = ?",
               (int(report_id), household_id))
    return True


def view_rows(household_id: int, params, today: date | None = None) -> dict:
    """The whole Reports page as one dict — the tabs, the tiles and the two panels."""
    from . import cashflow as cf
    today = today or db.local_today()
    date_range = resolve_range(household_id, params, today)
    filters = cf.filters_from(params)
    tab = normalize_tab(params.get("tab"), params.get("flow"))
    side = "income" if tab == "income" else "expense"
    dimension = cf.normalize_dimension(params.get("group"))
    view = normalize_view(params.get("viz"))
    compare_on = str(params.get("compare") or "") in {"1", "on", "true"}
    depth = "group" if str(params.get("sankey")) == "group" else "category"

    totals = report_totals(household_id, date_range["start"], date_range["end"], filters)
    before = report_totals(household_id, date_range["prev_start"], date_range["prev_end"], filters)
    tiles = {
        "income": {"now": totals["income_cents"], "compare": compare(totals["income_cents"], before["income_cents"], True)},
        "expense": {"now": totals["expense_cents"], "compare": compare(totals["expense_cents"], before["expense_cents"], False)},
        "net": {"now": totals["net_cents"], "compare": compare(totals["net_cents"], before["net_cents"], True)},
        "rate": {"now": totals["savings_rate"], "before": before["savings_rate"]},
    }
    rows = dimension_view(household_id, date_range["start"], date_range["end"], side, dimension,
                          filters, (date_range["prev_start"], date_range["prev_end"]),
                          limit=26)
    pie = breakdown_pie([{**r, "spent_cents": r["cents"], "prev_cents": r["before_cents"],
                          "delta_cents": r["compare"]["delta_cents"],
                          "delta_pct": r["compare"]["delta_pct"]}
                         for r in rows["rows"]])
    if view == "line":
        series = line_series(household_id, date_range["start"], date_range["end"], side,
                             dimension, filters)
    else:
        series = None
    if view == "treemap":
        pie = treemap_rects(pie)
    flow = None
    if tab == "cashflow":
        flow = sankey_flow(household_id, date_range["start"], date_range["end"], depth, filters)

    # The period's own facts — the same three numbers the old "This month" card printed,
    # now for whatever range is open.
    counted = cashflow.rows_between(household_id, date_range["start"], date_range["end"], filters)
    side_rows = [r for r in counted if (r["kind"] == "income") == (side == "income")]
    signed = [r for r in side_rows
              if (int(r["amount_cents"]) > 0 if side == "income" else int(r["amount_cents"]) < 0)]
    largest = None
    if signed:
        pick = (max(signed, key=lambda r: int(r["amount_cents"])) if side == "income"
                else min(signed, key=lambda r: int(r["amount_cents"])))
        largest = {"name": pick["merchant"] or "Unknown",
                   "amount_cents": abs(int(pick["amount_cents"])),
                   "on_label": (pick["effective_on"] or "")[5:].replace("-", "/")}
    total_side = totals["income_cents"] if side == "income" else totals["expense_cents"]
    facts = {
        "largest": largest,
        "avg_cents": (total_side // len(side_rows)) if side_rows else 0,
        "count": len(side_rows),
        "txn_count": totals["count"],
        "mode": side,
    }
    trend = _trend_for_page(household_id)
    label = DIMENSION_LABELS[dimension]
    return {
        "tab": tab,
        "tabs": [{"key": k, "label": v, "active": k == tab} for k, v in TABS],
        "views": [{"key": k, "label": v, "active": k == view} for k, v in VIEWS],
        "view": view,
        "side": side,
        "dimension": dimension,
        "dimension_label": label[0],
        "dimension_plural": label[1],
        "compare": compare_on,
        "depth": depth,
        "range": date_range,
        "totals": totals,
        "before": before,
        "tiles": tiles,
        "rows": rows,
        "pie": pie,
        "series": series,
        "sankey": flow,
        "filters": filters,
        "filter_labels": cf.filter_labels(household_id, filters),
        "filters_active": bool(filters),
        "overlapping": dimension == "tag",
        "saved": list_saved(household_id),
        "query": params.get("__query", ""),
        "facts": facts,
        "trend": trend["rows"],
        "max_bar": trend["top_cents"],
        "trend_scale": trend["ticks"],
        "today": today.isoformat(),
    }


def _trend_for_page(household_id: int) -> dict:
    """The last-12-months strip: the same numbers, with the axis the old card used."""
    rows = trend(household_id, 12)
    scale = trend_scale(max([row["expense_cents"] for row in rows] + [1]))
    return {"rows": rows, "top_cents": scale["top_cents"], "ticks": scale["ticks"]}
