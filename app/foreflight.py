"""Read ForeFlight logbook data.

Two inputs are supported:
- the CSV that ForeFlight on the web exports (Logbook > Export), which has an
  Aircraft Table section followed by a Flights Table section;
- JSON entries as the ForeFlight connector returns them, posted to the ingest API.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import date

OIL_FIELD = re.compile(r"oil", re.I)
FUEL_FIELD = re.compile(r"fuel", re.I)


def _num(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    if ":" in s:  # HH:MM duration
        h, m = s.split(":", 1)
        try:
            return round(int(h) + int(m) / 60, 2)
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _custom_name(header: str) -> str:
    """'[Numeric]Oil Added' -> 'Oil Added'."""
    return re.sub(r"^\[[^\]]*\]", "", header).strip()


def source_key(tail: str, d: str, frm: str | None, to: str | None, time_out: str | None, total) -> str:
    raw = "|".join(str(x or "") for x in (tail.upper(), d, frm, to, time_out, total))
    return "ffcsv:" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def parse_csv(text: str) -> list[dict]:
    """Return flight dicts (columns of the flights table plus 'tail')."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    start = None
    for i, r in enumerate(rows):
        if r and r[0].strip() == "Date" and "AircraftID" in [c.strip() for c in r]:
            start = i
            break
    if start is None:
        raise ValueError("No Flights Table header found. Is this a ForeFlight logbook CSV export?")
    header = [c.strip() for c in rows[start]]
    col = {h: n for n, h in enumerate(header)}
    custom = {h: _custom_name(h) for h in header if h.startswith("[")}
    oil_col = next((h for h, name in custom.items() if OIL_FIELD.search(name)), None)
    fuel_col = next((h for h, name in custom.items() if FUEL_FIELD.search(name)), None)

    def get(r, name):
        n = col.get(name)
        return r[n].strip() if n is not None and n < len(r) else ""

    out = []
    for r in rows[start + 1:]:
        d = get(r, "Date")
        try:
            date.fromisoformat(d)
        except ValueError:
            continue  # blank rows, type rows, trailing sections
        tail = get(r, "AircraftID")
        landings = _num(get(r, "AllLandings"))
        flight = {
            "tail": tail,
            "date": d,
            "route_from": get(r, "From") or None,
            "route_to": get(r, "To") or None,
            "route": get(r, "Route") or None,
            "time_out": get(r, "TimeOut") or None,
            "time_in": get(r, "TimeIn") or None,
            "total_time": _num(get(r, "TotalTime")),
            "hobbs_start": _num(get(r, "HobbsStart")),
            "hobbs_end": _num(get(r, "HobbsEnd")),
            "tach_start": _num(get(r, "TachStart")),
            "tach_end": _num(get(r, "TachEnd")),
            "oil_added_qt": _num(get(r, oil_col)) if oil_col else None,
            "fuel_added_gal": _num(get(r, fuel_col)) if fuel_col else None,
            "landings": int(landings) if landings is not None else None,
            "remarks": get(r, "PilotComments") or None,
        }
        flight["source"] = "foreflight_csv"
        flight["source_key"] = source_key(tail, d, flight["route_from"], flight["route_to"],
                                          flight["time_out"], flight["total_time"])
        out.append(flight)
    return out


def from_connector(entry: dict) -> dict:
    """Map one entry from the ForeFlight connector's list_logbook_entries."""
    route = entry.get("route") or {}
    ac = entry.get("aircraft") or {}
    custom = {(_custom_name(k) if isinstance(k, str) else k): v
              for k, v in (entry.get("custom_fields") or {}).items()} if isinstance(entry.get("custom_fields"), dict) else {}
    oil = next((v for k, v in custom.items() if OIL_FIELD.search(str(k))), None)
    landings = sum(e.get("count", 0) for e in entry.get("events", []) if e.get("type") == "landing") or None
    return {
        "tail": ac.get("tail_number", ""),
        "date": entry["date"],
        "route_from": route.get("from"),
        "route_to": route.get("to"),
        "route": route.get("route"),
        "time_out": entry.get("time_out"),
        "time_in": entry.get("time_in"),
        "total_time": entry.get("total_hours"),
        "hobbs_start": entry.get("hobbs_start"),
        "hobbs_end": entry.get("hobbs_end"),
        "tach_start": entry.get("tach_start"),
        "tach_end": entry.get("tach_end"),
        "oil_added_qt": _num(oil),
        "fuel_added_gal": None,
        "landings": landings,
        "remarks": entry.get("remarks"),
        "source": "foreflight_api",
        "source_key": "ff:" + entry["logbook_entry_id"],
    }
