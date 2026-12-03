"""Reports: monthly summaries, category/merchant/group breakdown, top lists, trend."""
from __future__ import annotations

import calendar
from datetime import date

from . import budgets, categories, db, money

# The Display dropdown. "group" rolls each category up to its top-level parent.
DIMENSIONS = {
    "category": {"singular": "Category", "plural": "categories"},
    "merchant": {"singular": "Merchant", "plural": "merchants"},
    "group": {"singular": "Group", "plural": "groups"},
}
VIZ_TYPES = ("pie", "sankey", "treemap")


def _month_bounds(month: str) -> tuple[str, str]:
    year, mon = (int(x) for x in month.split("-"))
    return f"{month}-01", f"{month}-{calendar.monthrange(year, mon)[1]:02d}"


def _category_names(household_id: int) -> dict[int, dict]:
    return {c["id"]: c for c in categories.list_categories(household_id)}


def _spend_by_category(household_id: int, start: str, end: str) -> dict[int, dict]:
    """Spend per category for a date range: ``{id: {total, count}}``.

    Splits are attributed to their line and count once for that line.
    """
    out: dict[int, dict] = {}

    def add(cat_id: int, total, count) -> None:
        bucket = out.setdefault(cat_id, {"total": 0, "count": 0})
        bucket["total"] += abs(int(total or 0))
        bucket["count"] += int(count or 0)

    rows = db.query_all(
        """SELECT category_id, SUM(amount_cents) AS total, COUNT(*) AS n FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ?
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0
             AND category_id IS NOT NULL AND amount_cents < 0
           GROUP BY category_id""",
        (household_id, start, end),
    )
    for row in rows:
        add(row["category_id"], row["total"], row["n"])

    split_rows = db.query_all(
        """SELECT s.category_id, SUM(s.amount_cents) AS total,
                  COUNT(DISTINCT s.transaction_id) AS n
           FROM transaction_splits s JOIN transactions t ON t.id = s.transaction_id
           WHERE t.household_id = ? AND t.posted_on BETWEEN ? AND ?
             AND t.deleted_at IS NULL AND t.is_transfer = 0 AND t.excluded = 0
             AND s.amount_cents < 0
           GROUP BY s.category_id""",
        (household_id, start, end),
    )
    for row in split_rows:
        add(row["category_id"], row["total"], row["n"])
    return out


def _merchant_totals(household_id: int, start: str, end: str) -> dict[str, dict]:
    """Spend per merchant for a date range, keyed on the case-folded name."""
    rows = db.query_all(
        """SELECT lower(COALESCE(NULLIF(TRIM(merchant), ''), 'No merchant')) AS key,
                  MAX(COALESCE(NULLIF(TRIM(merchant), ''), 'No merchant')) AS name,
                  COUNT(*) AS n, SUM(amount_cents) AS total
           FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ? AND amount_cents < 0
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0
           GROUP BY lower(COALESCE(NULLIF(TRIM(merchant), ''), 'No merchant'))""",
        (household_id, start, end),
    )
    return {
        row["key"]: {"name": row["name"], "count": int(row["n"]), "total": abs(int(row["total"]))}
        for row in rows
    }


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
        row["cls"] = index if index < PIE_SLICES else PIE_SLICES - 1
    return rows


def _dimension_rows(household_id: int, month: str, dimension: str,
                    names: dict[int, dict]) -> tuple[list[dict], int]:
    """Rows for one Display selection: category, merchant or rolled-up group."""
    start, end = _month_bounds(month)
    prev = budgets.shift_month(month, -1)
    prev_start, prev_end = _month_bounds(prev)
    current = _spend_by_category(household_id, start, end)
    previous = _spend_by_category(household_id, prev_start, prev_end)

    if dimension == "merchant":
        now = _merchant_totals(household_id, start, end)
        before = _merchant_totals(household_id, prev_start, prev_end)
        rows = [
            {"id": key, "name": value["name"], "count": value["count"],
             "spent_cents": value["total"], "prev_cents": before.get(key, {}).get("total", 0)}
            for key, value in now.items()
        ]
        rows = _with_deltas(rows, lambda r: r["prev_cents"], sum(r["spent_cents"] for r in rows))
        return rows, sum(r["spent_cents"] for r in rows)

    category_rows = []
    for cat_id, bucket in current.items():
        cat = names.get(cat_id, {"name": "Unknown", "kind": "expense"})
        if cat.get("kind") == "income":
            continue
        category_rows.append({
            "id": cat_id,
            "name": cat["name"],
            "count": bucket["count"],
            "spent_cents": bucket["total"],
            "prev_cents": previous.get(cat_id, {}).get("total", 0),
        })

    if dimension == "category":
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
                  viz: str = "pie") -> dict:
    if not valid_month(month):
        month = budgets.month_key()
    dimension = normalize_dimension(group)
    viz = normalize_viz(viz)
    start, end = _month_bounds(month)
    prev = budgets.shift_month(month, -1)
    names = _category_names(household_id)

    income = db.query_one(
        """SELECT COALESCE(SUM(amount_cents), 0) AS total FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ? AND amount_cents > 0
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0""",
        (household_id, start, end),
    )["total"]
    expense = db.query_one(
        """SELECT COALESCE(SUM(amount_cents), 0) AS total FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ? AND amount_cents < 0
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0""",
        (household_id, start, end),
    )["total"]

    rows, total_spent = _dimension_rows(household_id, month, dimension, names)
    pie = breakdown_pie(rows)
    if viz == "treemap":
        pie = treemap_rects(pie)
    flow = sankey(household_id, month, dimension, rows, names) if viz == "sankey" else None
    other_rows = [dict(r) for r in rows[PIE_SLICES:]]

    spending = db.query_one(
        """SELECT COUNT(*) AS n FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ? AND amount_cents < 0
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0""",
        (household_id, start, end),
    )["n"]
    largest = db.query_one(
        """SELECT merchant, amount_cents, posted_on FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ? AND amount_cents < 0
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0
           ORDER BY amount_cents ASC, id ASC LIMIT 1""",
        (household_id, start, end),
    )

    top = [dict(r) for r in rows[:10]]

    return {
        "month": month,
        "label": budgets.month_label(month),
        "prev": prev,
        "next": budgets.shift_month(month, 1),
        "start": start,
        "end": end,
        "income_cents": int(income),
        "expense_cents": abs(int(expense)),
        "net_cents": int(income) + int(expense),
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
        "spend_count": int(spending),
        "avg_cents": (abs(int(expense)) // int(spending)) if spending else 0,
        "largest": (
            {
                "name": largest["merchant"] or "Unknown",
                "amount_cents": abs(int(largest["amount_cents"])),
                "on": largest["posted_on"],
                "on_label": date.fromisoformat(largest["posted_on"]).strftime("%m/%d"),
            }
            if largest else None
        ),
        "txn_count": db.query_one(
            """SELECT COUNT(*) AS n FROM transactions WHERE household_id = ? AND posted_on BETWEEN ? AND ?
               AND deleted_at IS NULL""",
            (household_id, start, end),
        )["n"],
    }


SANKY_NODES = 9


def _flow_pairs(household_id: int, start: str, end: str) -> list[tuple]:
    """(category_id, merchant_key, merchant_name, cents) for the month's spending.

    A transaction with splits is represented only by its split lines, so the same
    dollars never flow through two ribbons. ``category_id`` may be None.
    """
    base = db.query_all(
        """SELECT t.category_id AS cat,
                  lower(COALESCE(NULLIF(TRIM(t.merchant), ''), 'No merchant')) AS mkey,
                  MAX(COALESCE(NULLIF(TRIM(t.merchant), ''), 'No merchant')) AS mname,
                  SUM(t.amount_cents) AS total
           FROM transactions t
           WHERE t.household_id = ? AND t.posted_on BETWEEN ? AND ? AND t.amount_cents < 0
             AND t.deleted_at IS NULL AND t.is_transfer = 0 AND t.excluded = 0
             AND NOT EXISTS (SELECT 1 FROM transaction_splits s0 WHERE s0.transaction_id = t.id)
           GROUP BY t.category_id, mkey""",
        (household_id, start, end),
    )
    out = [(r["cat"], r["mkey"], r["mname"], abs(int(r["total"]))) for r in base]
    splits = db.query_all(
        """SELECT s.category_id AS cat,
                  lower(COALESCE(NULLIF(TRIM(t.merchant), ''), 'No merchant')) AS mkey,
                  MAX(COALESCE(NULLIF(TRIM(t.merchant), ''), 'No merchant')) AS mname,
                  SUM(s.amount_cents) AS total
           FROM transaction_splits s JOIN transactions t ON t.id = s.transaction_id
           WHERE t.household_id = ? AND t.posted_on BETWEEN ? AND ? AND s.amount_cents < 0
             AND t.deleted_at IS NULL AND t.is_transfer = 0 AND t.excluded = 0
           GROUP BY s.category_id, mkey""",
        (household_id, start, end),
    )
    out.extend((r["cat"], r["mkey"], r["mname"], abs(int(r["total"]))) for r in splits)
    return out


def _short_label(text: str, limit: int = 24) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _sankey_stages(household_id: int, month: str, dimension: str,
                   names: dict[int, dict], rows: list[dict]) -> tuple[list, list]:
    """Node columns and links for the Sankey, one column per hierarchy level."""
    start, end = _month_bounds(month)
    pairs = _flow_pairs(household_id, start, end)
    roots = _root_categories(names)

    def cat_name(cat_id) -> str:
        if not cat_id:
            return "No category"
        return names.get(cat_id, {}).get("name", "Unknown")

    colour: dict[tuple, int] = {}
    for row in rows:
        if dimension == "category":
            colour[("c", row["id"])] = row["cls"]
        elif dimension == "merchant":
            colour[("m", row["id"])] = row["cls"]
        else:
            colour[("g", row["id"])] = row["cls"]

    links: dict[tuple, int] = {}
    stages: list[dict] = []

    if dimension == "group":
        values: dict[int, int] = {}
        for cat, _mkey, _mname, cents in pairs:
            if not cat:
                continue
            root = roots.get(cat, cat)
            values[root] = values.get(root, 0) + cents
        stages = [{("g", key): {"label": cat_name(key), "value": value}
                   for key, value in values.items()}]
        links = {(0, ("g", key), ("t", "spent")): value for key, value in values.items()}

    elif dimension == "category":
        groups: dict[int, int] = {}
        cats: dict[int, int] = {}
        for cat, _mkey, _mname, cents in pairs:
            if not cat:
                continue
            root = roots.get(cat, cat)
            groups[root] = groups.get(root, 0) + cents
            cats[cat] = cats.get(cat, 0) + cents
            links[(0, ("g", root), ("c", cat))] = links.get((0, ("g", root), ("c", cat)), 0) + cents
        stages = [
            {("g", key): {"label": cat_name(key), "value": value} for key, value in groups.items()},
            {("c", key): {"label": cat_name(key), "value": value} for key, value in cats.items()},
        ]

    else:  # merchant
        cats: dict[int, int] = {}
        merchants: dict[str, dict] = {}
        for cat, mkey, mname, cents in pairs:
            cat_key = cat or 0
            cats[cat_key] = cats.get(cat_key, 0) + cents
            bucket = merchants.setdefault(mkey, {"label": mname, "value": 0})
            bucket["value"] += cents
            links[(0, ("c", cat_key), ("m", mkey))] = links.get((0, ("c", cat_key), ("m", mkey)), 0) + cents
        stages = [
            {("c", key): {"label": cat_name(key), "value": value} for key, value in cats.items()},
            {("m", key): {"label": value["label"], "value": value["value"]}
             for key, value in merchants.items()},
        ]

    total = sum(node["value"] for node in stages[0].values()) if stages else 0
    stages = [dict(sorted(stage.items(), key=lambda item: -item[1]["value"])) for stage in stages]

    # Nine nodes a column keeps every label readable; the tail becomes one Other node.
    capped, remap = [], []
    for index, stage in enumerate(stages):
        items = list(stage.items())
        keep = dict(items[:SANKY_NODES])
        folded = {key: ("x", f"other{index}") for key, _ in items[SANKY_NODES:]}
        if folded:
            keep[("x", f"other{index}")] = {
                "label": "Other",
                "value": sum(node["value"] for _, node in items[SANKY_NODES:]),
            }
        capped.append(keep)
        remap.append(folded)
    if remap:
        folded_links: dict[tuple, int] = {}
        for (stage_index, src, dst), cents in links.items():
            src = remap[stage_index].get(src, src)
            if stage_index + 1 < len(remap):
                dst = remap[stage_index + 1].get(dst, dst)
            folded_links[(stage_index, src, dst)] = folded_links.get((stage_index, src, dst), 0) + cents
        links = folded_links
    stages = capped

    stages.append({("t", "spent"): {"label": "Spent", "value": total}})
    if len(stages) > 2:
        last = len(stages) - 2
        # Every penultimate node feeds the single Spent node.
        for key, node in stages[last].items():
            links[(last, key, ("t", "spent"))] = links.get((last, key, ("t", "spent")), 0) + node["value"]
    else:
        links = {(0, key, ("t", "spent")): node["value"] for key, node in stages[0].items()}

    return stages, links, colour, roots


def sankey(household_id: int, month: str, dimension: str, rows: list[dict],
           names: dict[int, dict]) -> dict | None:
    """A left-to-right flow: dimension -> next level -> Spent.

    Geometry is computed here (not in JS) so the SVG is plain server markup; the
    wrapper scrolls horizontally on a phone.
    """
    stages, links, colour, _roots = _sankey_stages(household_id, month, dimension, names, rows)
    if not stages or not stages[0]:
        return None
    total = sum(node["value"] for node in stages[0].values())
    if total <= 0:
        return None

    width = 900 if len(stages) == 3 else 640
    height = 380
    node_w, gap = 14, 9
    left_pad, right_pad = 150, 110
    span = width - left_pad - right_pad - node_w
    xs = [left_pad + (span * i / (len(stages) - 1)) for i in range(len(stages))]
    scale = (height - gap * (max(len(s) for s in stages) - 1)) / total
    # Tiny nodes get a 1.5px floor, which can push a column past the box; shrink until it fits.
    for _ in range(4):
        tallest = max(sum(max(1.5, node["value"] * scale) for node in stage.values())
                      + gap * (len(stage) - 1) for stage in stages)
        if tallest <= height:
            break
        scale *= (height - 2) / tallest

    for index, (stage, x) in enumerate(zip(stages, xs)):
        column_height = sum(node["value"] * scale for node in stage.values()) + gap * (len(stage) - 1)
        y = (height - column_height) / 2
        for rank, (key, node) in enumerate(stage.items()):
            node["key"] = key
            node["x"] = round(x, 2)
            node["y"] = round(y, 2)
            node["w"] = node_w
            node["h"] = round(max(1.5, node["value"] * scale), 2)
            node["share_pct"] = node["value"] / total * 100
            node["side"] = "left" if index == 0 else "right"
            node["label"] = _short_label(node["label"], 26 if index == 0 else 24)
            node["cls"] = colour.get(key)
            node["is_total"] = key == ("t", "spent")
            if node["is_total"]:
                node["cls"] = 8
            elif node["cls"] is None:
                node["cls"] = 8 if str(key[1]).startswith("other") else rank % 8
            node["title"] = f"{node['label']} · {money.format_money(node['value'])} · {node['share_pct']:.0f}%"
            y += node["h"] + gap

    positioned = {node["key"]: node for stage in stages for node in stage.values()}
    out_cursor = {key: node["y"] for key, node in positioned.items()}
    in_cursor = {key: node["y"] for key, node in positioned.items()}
    out_links = []
    for (stage_index, src, dst), cents in sorted(
            links.items(), key=lambda item: (positioned.get(item[0][2], {}).get("y", 0),
                                             positioned.get(item[0][1], {}).get("y", 0))):
        source = positioned.get(src)
        target = positioned.get(dst)
        if not source or not target or cents <= 0:
            continue
        thickness = max(0.8, cents * scale)
        y0 = out_cursor[src]
        y1 = in_cursor[dst]
        out_cursor[src] += thickness
        in_cursor[dst] += thickness
        x0 = source["x"] + node_w
        x1 = target["x"]
        mid = (x0 + x1) / 2
        out_links.append({
            "d": (f"M{x0:.1f},{y0:.1f} C{mid:.1f},{y0:.1f} {mid:.1f},{y1:.1f} {x1:.1f},{y1:.1f} "
                  f"L{x1:.1f},{y1 + thickness:.1f} C{mid:.1f},{y1 + thickness:.1f} "
                  f"{mid:.1f},{y0 + thickness:.1f} {x0:.1f},{y0 + thickness:.1f} Z"),
            "cls": source["cls"],
            "title": f"{source['label']} → {target['label']} · {money.format_money(int(cents))}",
        })

    nodes = []
    for stage in stages:
        for node in stage.values():
            node = {k: v for k, v in node.items() if k != "key"}
            nodes.append(node)
    return {
        "nodes": nodes,
        "links": out_links,
        "width": width,
        "height": height,
        "columns": len(stages),
        "total_cents": total,
    }


def trend(household_id: int, months: int = 12) -> list[dict]:
    current = budgets.month_key()
    keys = [budgets.shift_month(current, -i) for i in range(months - 1, -1, -1)]
    start = keys[0] + "-01"
    end = _month_bounds(keys[-1])[1]
    rows = db.query_all(
        """SELECT substr(posted_on, 1, 7) AS m,
                  SUM(CASE WHEN amount_cents > 0 THEN amount_cents ELSE 0 END) AS income,
                  SUM(CASE WHEN amount_cents < 0 THEN amount_cents ELSE 0 END) AS expense
           FROM transactions
           WHERE household_id = ? AND posted_on BETWEEN ? AND ?
             AND deleted_at IS NULL AND is_transfer = 0 AND excluded = 0
           GROUP BY m""",
        (household_id, start, end),
    )
    by_month = {r["m"]: r for r in rows}
    out = []
    for key in keys:
        row = by_month.get(key)
        income = int(row["income"]) if row else 0
        expense = abs(int(row["expense"])) if row else 0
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
    return [dict(r) for r in db.query_all(
        """SELECT t.posted_on, t.merchant, t.amount_cents, c.name AS category, a.name AS account, t.notes
           FROM transactions t
           LEFT JOIN categories c ON c.id = t.category_id
           LEFT JOIN accounts a ON a.id = t.account_id
           WHERE t.household_id = ? AND t.posted_on BETWEEN ? AND ? AND t.deleted_at IS NULL
           ORDER BY t.posted_on, t.id""",
        (household_id, start, end),
    )]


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
