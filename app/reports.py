"""Reports: monthly summaries, category/merchant/group breakdown, top lists, trend."""
from __future__ import annotations

import calendar
from datetime import date
from urllib.parse import urlencode

from . import budgets, categories, db, money, spend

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
