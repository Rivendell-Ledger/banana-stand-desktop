"""Forecasting: life events on top of the retirement engine, and can-I-afford-this.

The engine itself is `app/retirement.py` and its maths is not touched here. A life event
is a row in `life_events`; a scenario is a COPY of the household's plan with the enabled
events translated into additive cash-flow rows the engine already understands
(`plan["adjustments"]` — the timed spending the Setup tab exposes) plus, for a Retire
event only, a shifted retirement age. With zero enabled events the copy is the plan
itself, so the "with events" run is the baseline run, byte for byte.

Everything is integer cents at the boundary; the engine works in dollars, so conversions
happen once, at the edge.
"""
from __future__ import annotations

import copy
from datetime import date

from . import db, networth, retirement

KINDS: tuple[tuple[str, str, str], ...] = (
    ("home", "Buy a home", "Price, down payment, rate and term — the payment is cash flow"),
    ("expense", "One-time expense", "A single year's cost: a wedding, a roof, a car"),
    ("expense_recurring", "Recurring expense", "A new cost that starts and maybe ends"),
    ("income", "Income change", "Extra income, or income that stops"),
    ("kid", "Have a kid", "A yearly cost for a number of years"),
    ("retire", "Retire", "Move a retirement age"),
)
KIND_LABELS = {key: label for key, label, _ in KINDS}
WITHDRAWAL_ORDER = "Cash → brokerage → traditional IRA → 401(k) → HSA → Roth"

FIELDS = ("kind", "name", "amount_cents", "extra_cents", "rate_pct", "term_months",
          "start_year", "end_year", "age", "enabled", "notes")


# ---------------------------------------------------------------- rows
def list_events(household_id: int, enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM life_events WHERE household_id = ?"
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY start_year, id"
    rows = [dict(r) for r in db.query_all(sql, (household_id,))]
    for row in rows:
        row["kind_label"] = KIND_LABELS.get(row["kind"], row["kind"])
        row["enabled"] = bool(row["enabled"])
        row["amount_dollars"] = round(int(row["amount_cents"]) / 100, 2)
    return rows


def get(household_id: int, event_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM life_events WHERE household_id = ? AND id = ?",
                       (household_id, event_id))
    return dict(row) if row else None


def create(household_id: int, kind: str, name: str, amount_cents: int = 0,
           extra_cents: int = 0, rate_pct: float = 0, term_months: int = 360,
           start_year: int = 0, end_year: int | None = None, age: int | None = None,
           notes: str | None = None, enabled: int = 1) -> int:
    if kind not in KIND_LABELS:
        raise ValueError("Pick a kind of event.")
    if not (name or "").strip():
        raise ValueError("Give the event a name.")
    year = int(start_year or db.local_today().year)
    if year < 1900 or year > 2200:
        raise ValueError("Pick a year inside the plan.")
    now = db.utcnow()
    return int(db.execute(
        """INSERT INTO life_events(household_id, kind, name, amount_cents, extra_cents, rate_pct,
               term_months, start_year, end_year, age, enabled, notes, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (household_id, kind, name.strip()[:60], max(0, int(amount_cents)),
         max(0, int(extra_cents)), float(rate_pct or 0), int(term_months or 360), year,
         int(end_year) if end_year else None, int(age) if age else None,
         1 if enabled else 0, notes, now, now)))


def update(household_id: int, event_id: int, **fields) -> None:
    sets, args = [], []
    for key, value in fields.items():
        if key not in FIELDS:
            continue
        sets.append(f"{key} = ?")
        args.append(value)
    if not sets:
        return
    sets.append("updated_at = ?")
    args.append(db.utcnow())
    args += [household_id, event_id]
    db.execute(f"UPDATE life_events SET {', '.join(sets)} WHERE household_id = ? AND id = ?",
               tuple(args))


def set_enabled(household_id: int, event_id: int, enabled: bool) -> None:
    update(household_id, event_id, enabled=1 if enabled else 0)


def delete(household_id: int, event_id: int) -> None:
    db.execute("DELETE FROM life_events WHERE household_id = ? AND id = ?",
               (household_id, event_id))


def move(household_id: int, event_id: int, start_year: int) -> None:
    year = int(start_year)
    if year < 1900 or year > 2200:
        raise ValueError("That year is outside the plan.")
    update(household_id, event_id, start_year=year)


# ---------------------------------------------------------------- scenario
def monthly_payment_cents(principal_cents: int, rate_pct: float, term_months: int) -> int:
    """Standard amortisation, in integer cents.

    P·r / (1 − (1+r)^−n), and P/n when the rate is zero. The textbook case: $200,000 at
    6% over 30 years is $1,199.10 a month.
    """
    principal = int(principal_cents)
    months = int(term_months)
    if principal <= 0 or months <= 0:
        return 0
    rate = float(rate_pct or 0) / 100 / 12
    if rate <= 0:
        return int(round(principal / months))
    factor = (1 + rate) ** (-months)
    payment = principal * rate / (1 - factor)
    return int(round(payment))


def total_interest_cents(principal_cents: int, rate_pct: float, term_months: int) -> int:
    payment = monthly_payment_cents(principal_cents, rate_pct, term_months)
    return max(0, payment * int(term_months) - int(principal_cents))


def _spend_row(name: str, annual_dollars: float, start_year: int | None,
               end_year: int | None) -> dict:
    return {"name": name[:40], "annual": round(annual_dollars, 2),
            "start_year": start_year, "end_year": end_year, "inflates": False}


def event_rows(event: dict, plan: dict) -> list[dict]:
    """One event → zero or more additive cash-flow rows (dollars, spending sign)."""
    kind = event.get("kind")
    year = int(event.get("start_year") or db.local_today().year)
    end = int(event["end_year"]) if event.get("end_year") else None
    label = (event.get("name") or KIND_LABELS.get(kind, "Event"))[:40]
    if kind == "home":
        price = int(event.get("amount_cents") or 0)
        down = int(event.get("extra_cents") or 0)
        principal = max(0, price - down)
        monthly = monthly_payment_cents(principal, float(event.get("rate_pct") or 0),
                                        int(event.get("term_months") or 360))
        rows = []
        if down:
            rows.append(_spend_row(f"{label} down payment", down / 100, year, year))
        if monthly:
            rows.append(_spend_row(f"{label} mortgage", monthly * 12 / 100, year, end))
        return rows
    if kind == "expense":
        return [_spend_row(label, int(event.get("amount_cents") or 0) / 100, year, year)]
    if kind == "expense_recurring":
        return [_spend_row(label, int(event.get("amount_cents") or 0) / 100, year, end)]
    if kind == "income":
        # A negative spending row is extra cash flow. It is NOT taxed as income here and
        # the page says so — the engine taxes withdrawals and RMDs, not scenario rows.
        return [_spend_row(label, -int(event.get("amount_cents") or 0) / 100, year, end)]
    if kind == "kid":
        years = end - year + 1 if end and end >= year else 18
        cost = int(event.get("amount_cents") or 0) / 100
        return [_spend_row(label, cost, year, year + max(1, years) - 1)]
    if kind == "retire":
        return []
    return []


def scenario_plan(plan: dict, events: list[dict]) -> dict:
    """A copy of the plan with the enabled events applied. Never mutates `plan`."""
    scenario = copy.deepcopy(plan)
    rows = list(scenario.get("adjustments") or [])
    for event in events:
        if not event.get("enabled", True):
            continue
        rows.extend(event_rows(event, plan))
        if event.get("kind") == "retire" and event.get("age"):
            people = scenario.get("people") or []
            for person in people:
                if person.get("birth_year"):
                    person["retire_age"] = int(event["age"])
                    break
    scenario["adjustments"] = rows
    return scenario


def apply_view(plan: dict, retire_age: int | None, end_age: int | None) -> dict:
    view = copy.deepcopy(plan)
    if retire_age:
        for person in view.get("people") or []:
            if person.get("birth_year"):
                person["retire_age"] = int(retire_age)
                break
    if end_age:
        view["max_age"] = int(end_age)
    return view


def _year_values(result: dict) -> dict[int, int]:
    return {int(row["year"]): int(row["portfolio_cents"]) for row in result.get("years") or []}


def _points(values: list[int], hi_cents: int, width: int = 760, height: int = 220) -> str:
    return networth.line_points(values, width, height, lo=0, hi=max(1, hi_cents))


def timeline(household_id: int, plan: dict, baseline: dict | None = None,
             retire_age: int | None = None, end_age: int | None = None) -> dict:
    """The scenario timeline: baseline and with-events net worth on one age axis."""
    view = apply_view(plan, retire_age, end_age)
    base = baseline if baseline is not None else retirement.project(household_id, view)
    if not base.get("ready"):
        return {"ready": False, "reason": base.get("reason") or "Add birth years to run the plan.",
                "events": list_events(household_id), "with_events": False}
    events = list_events(household_id)
    enabled = [e for e in events if e["enabled"]]
    scenario = retirement.project(household_id, scenario_plan(view, enabled)) if enabled else base
    years = [int(row["year"]) for row in base["years"]]
    base_by_year = _year_values(base)
    scen_by_year = _year_values(scenario)
    base_vals = [base_by_year.get(y, 0) for y in years]
    scen_vals = [scen_by_year.get(y, 0) for y in years]
    hi = max(base_vals + scen_vals + [1])
    hi = int(hi * 1.05)
    start, end = years[0], years[-1]
    markers = []
    span = max(1, end - start)
    for event in events:
        pct = (int(event["start_year"]) - start) / span * 100
        markers.append({**event, "pct": max(0.0, min(99.0, round(pct, 2)))})
    retire_year = int(base.get("retirement_year") or start)
    return {
        "ready": True,
        "with_events": bool(enabled),
        "enabled_count": len(enabled),
        "events": events,
        "markers": markers,
        "start": start,
        "end": end,
        "labels": [str(y) for y in years],
        "ages": base["chart"].get("ages") or [],
        "baseline_points": _points(base_vals, hi),
        "baseline_area": f"6,214 {_points(base_vals, hi)} 754,214",
        "events_points": _points(scen_vals, hi) if enabled else "",
        "baseline_series": [round(v / 100, 2) for v in base_vals],
        "events_series": [round(v / 100, 2) for v in scen_vals] if enabled else [],
        "hi": round(hi / 100, 2),
        "retire_year": retire_year,
        "retire_pct": max(0.0, min(99.0, round((retire_year - start) / span * 100, 2))),
        "baseline_at_retirement_cents": int(base.get("balance_at_retirement_cents") or 0),
        "with_events_at_retirement_cents": int(scenario.get("balance_at_retirement_cents") or 0),
        "baseline_final_cents": int(base.get("final_cents") or 0),
        "with_events_final_cents": int(scenario.get("final_cents") or 0),
        "baseline_succeeds": bool(base.get("succeeded")),
        "with_events_succeeds": bool(scenario.get("succeeded")),
        "assumptions": {
            "return_pct": plan.get("return_pct"),
            "inflation_pct": plan.get("inflation_pct"),
            "ss_age": (plan.get("ss") or [{}])[0].get("claim_age"),
            "withdrawal_order": WITHDRAWAL_ORDER,
            "max_age": view.get("max_age"),
        },
    }


def affordability(plan: dict, tl: dict, price_cents: int, down_cents: int,
                  rate_pct: float, term_months: int) -> dict:
    """Can I afford this house? Plain language, with every number it used."""
    principal = max(0, int(price_cents) - int(down_cents))
    monthly = monthly_payment_cents(principal, rate_pct, term_months)
    interest = total_interest_cents(principal, rate_pct, term_months)
    gross = 0.0
    for row in plan.get("income") or []:
        periods = retirement.PERIODS_PER_YEAR.get(row.get("frequency") or "annual", 1)
        gross += float(row.get("gross") or 0) * periods
    spending = float(plan.get("spending") or 0)
    savings = sum(float(r.get("savings_monthly") or 0) for r in plan.get("income") or []) * 12
    surplus = int(round((gross - spending - savings) / 12 * 100))
    savings_rate = round((gross - spending) / gross * 100, 1) if gross > 0 else None
    delta = int(tl.get("with_events_at_retirement_cents") or 0) - int(tl.get("baseline_at_retirement_cents") or 0)
    if gross <= 0:
        verdict = ("Add a salary on the Setup tab and this card can weigh the payment against "
                   "your cash flow.")
        tone = "unknown"
    elif surplus <= 0:
        verdict = (f"The payment is {_money(monthly)} a month and the plan has no spare monthly "
                   f"cash flow, so it would come out of savings.")
        tone = "tight"
    elif monthly <= surplus * 0.8:
        verdict = (f"{_money(monthly)} a month fits inside {_money(surplus)} of spare cash flow, "
                   f"with room to spare.")
        tone = "good"
    elif monthly <= surplus:
        verdict = (f"{_money(monthly)} a month fits, but uses {monthly / surplus * 100:.0f}% of "
                   f"the {_money(surplus)} the plan has spare.")
        tone = "watch"
    else:
        verdict = (f"{_money(monthly)} a month is {_money(monthly - surplus)} more than the "
                   f"{_money(surplus)} of spare cash flow — the rest comes out of savings.")
        tone = "tight"
    return {
        "price_cents": int(price_cents),
        "down_cents": int(down_cents),
        "principal_cents": principal,
        "monthly_cents": monthly,
        "interest_cents": interest,
        "term_months": int(term_months),
        "rate_pct": float(rate_pct or 0),
        "surplus_cents": max(0, surplus),
        "savings_rate_pct": savings_rate,
        "at_retirement_delta_cents": delta,
        "verdict": verdict,
        "tone": tone,
        "ready": gross > 0,
    }


def _money(cents: int) -> str:
    from . import money
    return money.format_money(int(cents))


def view_state(plan: dict) -> dict:
    """What the assumptions panel reads: the planner's own numbers, nothing invented."""
    return {
        "return_pct": plan.get("return_pct"),
        "volatility_pct": plan.get("return_volatility_pct"),
        "inflation_pct": plan.get("inflation_pct"),
        "ss_age": (plan.get("ss") or [{}])[0].get("claim_age"),
        "withdrawal_order": WITHDRAWAL_ORDER,
        "max_age": plan.get("max_age"),
        "tax": "Federal brackets + state, taxable Social Security, SECURE 2.0 RMDs",
    }


def default_plan_year(plan: dict) -> int:
    return min(date.today().year + 1, int(plan.get("max_age") or 95) + 1900)
