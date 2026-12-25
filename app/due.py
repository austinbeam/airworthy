"""Pure due-date and consumption logic. No database or web code here."""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, timedelta

OK, DUE_SOON, OVERDUE, UNKNOWN = "ok", "due_soon", "overdue", "unknown"
_RANK = {OVERDUE: 3, DUE_SOON: 2, UNKNOWN: 1, OK: 0}

VOR_IFR_DAYS = 30  # 14 CFR 91.171(a)
VOR_MAX_ERROR = {  # 14 CFR 91.171(b)/(c): allowed bearing error in degrees
    "VOT": 4.0,
    "ground checkpoint": 4.0,
    "airborne checkpoint": 6.0,
    "airborne radial": 6.0,
    "dual VOR": 4.0,  # difference between the two receivers
}


def add_months(d: date, months: int, end_of_month: bool = False) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, last if end_of_month else min(d.day, last))


NAV_CYCLE_DAYS = 28
_NAV_ANCHOR = date(2026, 1, 22)  # cycle 2601


@dataclass(frozen=True)
class NavCycle:
    """One 28-day navigation database cycle. The FAA, Jeppesen and Garmin all use these dates."""
    effective: date

    @property
    def expires(self) -> date:
        """The day the next cycle takes over (at 0901Z)."""
        return self.effective + timedelta(days=NAV_CYCLE_DAYS)

    @property
    def number(self) -> str:
        """Two digits of the year, then the cycle's place in that year."""
        return f"{self.effective:%y}{(self.effective.timetuple().tm_yday - 1) // NAV_CYCLE_DAYS + 1:02d}"


def nav_cycle(on: date, ahead: int = 0) -> NavCycle:
    """The cycle in effect on a date, or one a number of cycles after it."""
    n = (on - _NAV_ANCHOR).days // NAV_CYCLE_DAYS + ahead
    return NavCycle(_NAV_ANCHOR + timedelta(days=n * NAV_CYCLE_DAYS))


@dataclass
class Due:
    status: str
    due_date: date | None = None
    due_hours: float | None = None
    days_left: int | None = None
    hours_left: float | None = None
    reasons: list[str] = field(default_factory=list)


def item_due(item: dict, today: date, current_hours: dict[str, float | None]) -> Due:
    """Work out when a maintenance item is due.

    item uses the column names from the items table. current_hours maps
    'tach'/'hobbs' to the latest meter reading. The item is due at the
    earliest of its date and hour limits.
    """
    due_date = None
    due_hours = None
    last_date = date.fromisoformat(item["last_done_date"]) if item.get("last_done_date") else None

    if item.get("due_date_fixed"):
        due_date = date.fromisoformat(item["due_date_fixed"])
    elif item.get("schedule") == "nav":
        due_date = nav_cycle(last_date).expires if last_date else None
    elif last_date and (item.get("interval_months") or item.get("interval_days")):
        candidates = []
        if item.get("interval_months"):
            candidates.append(add_months(last_date, item["interval_months"], bool(item.get("end_of_month"))))
        if item.get("interval_days"):
            candidates.append(last_date + timedelta(days=item["interval_days"]))
        due_date = min(candidates)

    if item.get("due_hours_fixed") is not None:
        due_hours = item["due_hours_fixed"]
    elif item.get("interval_hours") and item.get("last_done_hours") is not None:
        due_hours = item["last_done_hours"] + item["interval_hours"]

    if due_date is None and due_hours is None:
        return Due(UNKNOWN, reasons=["never signed off"])

    status = OK
    reasons: list[str] = []
    days_left = hours_left = None
    if due_date is not None:
        days_left = (due_date - today).days
        if item.get("schedule") == "nav" and days_left == 0:  # the new cycle is already in effect
            status = OVERDUE
            reasons.append("expired today")
        elif days_left < 0:
            status = OVERDUE
            reasons.append(f"{-days_left} days past {due_date.isoformat()}")
        elif days_left <= item.get("warn_days", 30):
            status = worst(status, DUE_SOON)
            reasons.append(f"{days_left} days left")
    now = current_hours.get(item.get("meter") or "tach")
    if due_hours is not None:
        if now is None:
            status = worst(status, UNKNOWN)
            reasons.append(f"no {item.get('meter', 'tach')} reading yet")
        else:
            hours_left = round(due_hours - now, 1)
            if hours_left < 0:
                status = OVERDUE
                reasons.append(f"{-hours_left:.1f} hrs past {due_hours:.1f}")
            elif hours_left <= item.get("warn_hours", 10):
                status = worst(status, DUE_SOON)
                reasons.append(f"{hours_left:.1f} hrs left")
    return Due(status, due_date, due_hours, days_left, hours_left, reasons)


def worst(a: str, b: str) -> str:
    return a if _RANK[a] >= _RANK[b] else b


def vor_status(last_check: date | None, today: date, warn_days: int = 7) -> Due:
    """IFR use needs a VOR check within the preceding 30 days (91.171)."""
    if last_check is None:
        return Due(OVERDUE, reasons=["no VOR check on record"])
    # "within the preceding 30 days": a check on day D is good through D + 30.
    good_through = last_check + timedelta(days=VOR_IFR_DAYS)
    left = (good_through - today).days
    if left < 0:
        return Due(OVERDUE, good_through, days_left=left, reasons=[f"expired {good_through.isoformat()}"])
    if left <= warn_days:
        return Due(DUE_SOON, good_through, days_left=left, reasons=[f"{left} days left"])
    return Due(OK, good_through, days_left=left)


def vor_within_limits(method: str, error: float | None, error_2: float | None = None) -> bool | None:
    limit = VOR_MAX_ERROR.get(method)
    if limit is None or error is None:
        return None
    if method == "dual VOR":
        diff = abs(error - error_2) if error_2 is not None else abs(error)
        return diff <= limit
    return abs(error) <= limit and (error_2 is None or abs(error_2) <= limit)


@dataclass
class OilInterval:
    start_date: str
    end_date: str
    hours: float
    quarts: float

    @property
    def qt_per_hr(self) -> float | None:
        return round(self.quarts / self.hours, 3) if self.hours > 0 else None

    @property
    def hrs_per_qt(self) -> float | None:
        return round(self.hours / self.quarts, 1) if self.quarts > 0 else None


def oil_intervals(events: list[dict]) -> list[OilInterval]:
    """Consumption between oil additions.

    events: dicts with date, hours (tach), quarts, oil_change (bool), sorted
    by hours. Quarts added at an event are what was burned since the previous
    event, so each interval runs from one add to the next. A full oil change
    resets the chain because the quarts put in are not makeup oil.
    """
    out: list[OilInterval] = []
    prev = None
    for ev in sorted((e for e in events if e.get("hours") is not None), key=lambda e: (e["hours"], e["date"])):
        if ev.get("oil_change"):
            prev = ev
            continue
        if prev is not None and ev["quarts"]:
            out.append(OilInterval(prev["date"], ev["date"], round(ev["hours"] - prev["hours"], 1), ev["quarts"]))
        if ev["quarts"]:
            prev = ev
    return out


def oil_trend(intervals: list[OilInterval], recent: int = 3) -> dict:
    """Average consumption overall and over the last few intervals, plus a rising flag."""
    usable = [i for i in intervals if i.hours > 0]
    if not usable:
        return {"overall": None, "recent": None, "rising": False, "count": 0}

    def rate(xs):
        h = sum(i.hours for i in xs)
        return round(sum(i.quarts for i in xs) / h, 3) if h else None

    overall = rate(usable)
    last = rate(usable[-recent:])
    rising = len(usable) > recent and overall and last and last > overall * 1.25
    return {"overall": overall, "recent": last, "rising": bool(rising), "count": len(usable)}
