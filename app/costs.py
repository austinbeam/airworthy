"""What the airplane costs per hour, and what to set aside for the next overhaul."""
from __future__ import annotations

from datetime import date, timedelta

CATEGORIES = {"fuel": "Fuel", "maintenance": "Maintenance", "hangar": "Hangar", "insurance": "Insurance",
              "subscriptions": "Subscriptions", "other": "Other", "upgrade": "Upgrades"}


def times(e: dict, start: date, today: date) -> int:
    """How often an expense fell between start (exclusive) and today."""
    d = date.fromisoformat(e["date"])
    if not e["monthly"]:
        return int(start < d <= today)
    end = min(today, date.fromisoformat(e["ended"])) if e["ended"] else today
    n, y, m = 0, d.year, d.month
    while True:
        day = d.day
        while True:  # the 31st falls on the last day of shorter months
            try:
                due = date(y, m, day)
                break
            except ValueError:
                day -= 1
        if due > end:
            return n
        n += due > start
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def summary(expenses: list[dict], flights: list[dict], ac, engine: dict | None, today: date) -> dict:
    """The past 12 months. Upgrades are shown but left out of the hourly cost."""
    start = today - timedelta(days=365)
    by = {}
    for e in expenses:
        by[e["category"]] = by.get(e["category"], 0) + e["amount"] * times(e, start, today)
    by = {k: v for k, v in sorted(by.items(), key=lambda x: -x[1]) if v}
    hours = sum(f["total_time"] or 0 for f in flights if start < date.fromisoformat(f["date"]) <= today)
    running = sum(v for k, v in by.items() if k != "upgrade")
    out = {"by": by, "running": running, "hours": round(hours, 1), "per_hour": running / hours if hours >= 1 and running else None,
           "reserve_rate": None, "reserve": None, "engine_left": None}
    if ac["overhaul_cost"] and ac["overhaul_hours"]:
        out["reserve_rate"] = ac["overhaul_cost"] / ac["overhaul_hours"]
        if engine:
            out["reserve"] = min(ac["overhaul_cost"], out["reserve_rate"] * engine["now"])
            out["engine_left"] = ac["overhaul_hours"] - engine["now"]
    return out
