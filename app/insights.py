"""Turns due dates and logs into answers: can I fly, when does it land, is oil use changing.

Pure functions, no database or web code.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from . import due

DAYS_PER_MONTH = 30.4
MIN_PERIOD_HOURS = 15  # shorter oil periods are too noisy to compare


def day(d: date, today: date) -> str:
    text = f"{d:%b} {d.day}"
    return text if d.year == today.year else f"{text}, {d.year}"


def month(d: date, today: date) -> str:
    return f"{d:%B}" if d.year == today.year else f"{d:%B %Y}"


def pace(flights: list[dict], today: date) -> float | None:
    """Tach hours a month over the past year, or since the first flight if that's more recent."""
    metered = [f for f in flights if f["tach_start"] is not None and f["tach_end"] is not None]
    if not metered:
        return None
    first = min(date.fromisoformat(f["date"]) for f in metered)
    start = max(first, today - timedelta(days=365))
    months = (today - start).days / DAYS_PER_MONTH
    if months < 2:
        return None
    hours = sum(f["tach_end"] - f["tach_start"] for f in metered if date.fromisoformat(f["date"]) >= start)
    rate = hours / months
    return round(rate, 1) if rate >= 0.5 else None


@dataclass
class View:
    """One maintenance item, ready to show."""
    item: dict
    due: due.Due
    text: str              # "25.2 hours over", "Lapsed Jun 21"
    why: str               # "AD 78-23-01, every 100 hours"
    lands: date | None     # when it comes due, projecting hours at the current pace
    left: float            # 0..1 share of the interval remaining

    @property
    def status(self):
        return self.due.status


def interval_text(it: dict) -> str:
    if it.get("schedule") == "nav":
        return "every 28 days, on the published cycle dates"
    parts = []
    if it.get("interval_hours"):
        parts.append(f"{it['interval_hours']:g} hours")
    if it.get("interval_months"):
        m = it["interval_months"]
        parts.append(f"{m // 12} years" if m >= 24 and m % 12 == 0 else f"{m} months")
    if it.get("interval_days"):
        parts.append(f"{it['interval_days']} days")
    return "every " + " or ".join(parts) if parts else ""


def view(it: dict, d: due.Due, monthly: float | None, today: date) -> View:
    by_hours = None
    if d.hours_left is not None and monthly and it.get("meter", "tach") == "tach":
        by_hours = today + timedelta(days=round(d.hours_left / monthly * DAYS_PER_MONTH))
    # Say the limit that arrives first. Without a pace, an item within its hour warning wins.
    use_hours = d.hours_left is not None and (
        d.due_date is None or d.hours_left < 0 or (by_hours is not None and by_hours < d.due_date)
        or (by_hours is None and d.hours_left <= it.get("warn_hours", 10)))
    if d.days_left is not None and d.days_left < 0:
        use_hours = False
    lands = by_hours if use_hours else d.due_date

    if d.status == due.UNKNOWN and d.due_date is None and d.due_hours is None:
        text = "Date needed"
    elif use_hours:
        h = d.hours_left
        if h < 0:
            text = f"{-h:.1f} hours over"
        elif h < 10:
            text = f"{h:.1f} hours left"
        else:
            text = f"{h:.0f} hours left" + (f", about {month(lands, today)}" if lands else "")
    elif d.due_date is not None:
        n = d.days_left
        text = (f"Lapsed {day(d.due_date, today)}" if n < 0 else "Due today" if n == 0 and it.get("schedule") != "nav" else
                "Expired today" if n == 0 else
                f"{n} day{'' if n == 1 else 's'} left" if n < 60 else f"Due {day(d.due_date, today)}")
    else:
        text = f"Due at {d.due_hours:.1f}, no {it.get('meter', 'tach')} reading yet"

    left = 1.0
    if use_hours and it.get("interval_hours"):
        left = d.hours_left / it["interval_hours"]
    elif use_hours:
        left = d.hours_left / 500
    elif d.days_left is not None:
        span = it.get("interval_days") or (due.NAV_CYCLE_DAYS if it.get("schedule") == "nav" else None) or (it.get("interval_months") or 12) * DAYS_PER_MONTH
        left = d.days_left / span
    why = ", ".join(x for x in (it.get("reference"), interval_text(it)) if x)
    if it.get("schedule") == "nav" and d.due_date:
        loaded = due.nav_cycle(d.due_date - timedelta(days=1))
        why = f"Cycle {loaded.number}, {'expired' if d.days_left <= 0 else 'good until'} {day(loaded.expires, today)}"
    if not why:
        why = "Fixed limit" if it.get("required") else "Recommended limit, not a rule"
    return View(it, d, text, why[0].upper() + why[1:], lands, max(0.0, min(1.0, left)))


def order(views: list[View]) -> list[View]:
    """Problems first, required ones above the rest, then by when they land."""
    return sorted(views, key=lambda v: (v.status == due.OK, v.status != due.OK and not v.item.get("required"),
                                        v.lands or v.due.due_date or (date.max if v.status == due.OK else date.min)))


@dataclass
class Check:
    status: str            # ok | unknown | overdue
    text: str
    item_id: int | None = None
    vor: bool = False


def flight_check(rule: str, views: list[View], vor: due.Due, squawks: list, today: date) -> Check:
    """What the records say stands in the way of a VFR or IFR flight."""
    grounding = next((q for q in squawks if q["grounding"]), None)
    if grounding:
        return Check(due.OVERDUE, grounding["title"])
    wanted = ("vfr",) if rule == "vfr" else ("vfr", "ifr")
    needed = [v for v in order(views) if v.item.get("required") in wanted]
    late = next((v for v in needed if v.status == due.OVERDUE), None)
    if late:
        return Check(due.OVERDUE, f"{late.item['name']}: {late.text[0].lower() + late.text[1:]}", late.item["id"])
    if rule == "ifr" and vor.status == due.OVERDUE and vor.due_date:
        return Check(due.OVERDUE, f"VOR check lapsed {day(vor.due_date, today)}", vor=True)
    unknown = next((v for v in needed if v.status == due.UNKNOWN), None)
    if unknown:
        return Check(due.UNKNOWN, f"Confirm the {unknown.item['name']}", unknown.item["id"])
    if rule == "ifr" and vor.due_date is None:
        return Check(due.UNKNOWN, "No VOR check logged", vor=True)
    return Check(due.OK, "Nothing required is overdue")


def headline(vfr: Check, ifr: Check) -> str:
    problems = {(c.text) for c in (vfr, ifr) if c.status != due.OK}
    return {0: "Nothing required is overdue", 1: "One thing to settle before you fly"}.get(
        len(problems), "Two things to settle before you fly")


def shop_visit(views: list[View], today: date) -> tuple[list[View], date] | None:
    """The next group of items that land within 30 days of each other, in the coming year."""
    ahead = sorted((v for v in views if v.status == due.OK and v.lands and (v.lands - today).days <= 365),
                   key=lambda v: v.lands)
    for i, first in enumerate(ahead):
        group = [v for v in ahead[i:] if (v.lands - first.lands).days <= 30]
        if len(group) > 1:
            return group, first.lands
    return None


def tape(views: list[View], now: float | None) -> dict | None:
    """Marks for the tach tape: what falls due from a little behind now to 150 hours ahead."""
    if now is None:
        return None
    start = int((now - 30) // 10 * 10)
    end = start + 190
    px = 6
    marks, last, high = [], -999.0, True
    for v in sorted((v for v in views if v.due.due_hours is not None and v.item.get("meter", "tach") == "tach"
                     and start <= v.due.due_hours <= end - 22), key=lambda v: v.due.due_hours):
        x = (v.due.due_hours - start) * px
        high = not high if x - last < 165 else True
        last = x
        h = v.due.hours_left
        marks.append({"id": v.item["id"], "name": v.item["name"], "x": round(x), "high": high,
                      "text": f"{-h:.1f} over" if h < 0 else f"in {h:.1f} h" if h < 10 else f"in {h:.0f} h"})
    ticks = [{"x": (t - start) * px, "label": t if t % 20 == 0 else None} for t in range(start, end + 1, 5)]
    return {"width": (end - start) * px, "now_x": round((now - start) * px), "now": now, "marks": marks, "ticks": ticks}


def oil_periods(events: list[dict], extra_breaks: list[tuple[str, float]], today: date) -> list[dict]:
    """Tach hours per quart between oil changes (and annuals), oldest first."""
    ev = sorted((e for e in events if e.get("hours") is not None), key=lambda e: e["hours"])
    adds = [e for e in ev if e["quarts"] and not e.get("oil_change")]
    if len(adds) < 2:
        return []
    first, last = adds[0], adds[-1]
    breaks = sorted([(e["hours"], e["date"]) for e in ev if e.get("oil_change")] + [(h, d) for d, h in extra_breaks])
    marks = [(first["hours"], first["date"])]
    for h, d in breaks:
        if h - marks[-1][0] >= MIN_PERIOD_HOURS and last["hours"] - h >= MIN_PERIOD_HOURS:
            marks.append((h, d))
    out = []
    for i, (h0, d0) in enumerate(marks):
        final = i == len(marks) - 1
        h1, d1 = (last["hours"], last["date"]) if final else marks[i + 1]
        inside = [e["quarts"] for e in adds if h0 < e["hours"] <= h1]
        if len(inside) < 2 or h1 <= h0:
            continue
        a, b = date.fromisoformat(d0), date.fromisoformat(d1)
        label = f"Since {a:%b %Y}" if final else f"{a:%b} to {b:%b %Y}" if a.year == b.year else f"{a:%b %Y} to {b:%b %Y}"
        out.append({"label": label, "since": f"{a:%B %Y}", "hours": round(h1 - h0, 1), "quarts": sum(inside),
                    "hrs_per_qt": round((h1 - h0) / sum(inside), 1), "current": final})
    return out[-6:]


def oil_trend(periods: list[dict]) -> str | None:
    """'up' (using more oil), 'down', 'steady', or None if there's too little to compare."""
    if len(periods) < 2:
        return None
    r = [p["hrs_per_qt"] for p in periods]
    if r[-1] <= r[-2] * 0.8 or (len(r) > 2 and r[-1] < r[-2] < r[-3] and r[-1] <= r[-3] * 0.9):
        return "up"
    return "down" if r[-1] >= r[-2] * 1.2 else "steady"


NOT_AIRPORTS = {"TBD", "IFR", "VFR", "XC"}


def stops(f: dict) -> list[str]:
    """Airports for a flight, from its From/To or a free-typed Flight Circle route."""
    if f.get("route_from") or f.get("route_to"):
        return [x for x in (f.get("route_from"), f.get("route_to")) if x]
    words = re.split(r"[\s,>-]+", f.get("route") or "")
    return [w for w in words if re.fullmatch(r"[A-Z0-9]{3,4}", w) and w not in NOT_AIRPORTS]
