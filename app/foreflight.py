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


def from_remarks(remarks: str | None) -> dict:
    """Meter readings and oil typed in the remarks: 'Tach 1503.2, Hobbs 2003.7, oil 1 qt'.

    The connector doesn't return ForeFlight's own Hobbs and tach fields, but it does return remarks."""
    text, out = remarks or "", {}
    for meter in ("tach", "hobbs"):
        m = re.search(rf"\b{meter}(?:\s+(?:in|end|now))?\s*[:=]?\s*(\d[\d,]*(?:\.\d+)?)\b(?!\s*rpm)", text, re.I)
        if m:
            out[f"{meter}_end"] = float(m[1].replace(",", ""))
    m = re.search(r"\boil(?:\s+added)?\s*[:=+]?\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:qts?|quarts?)\b", text, re.I) \
        or re.search(r"(?<![\d.])(\d+(?:\.\d+)?|\.\d+)\s*(?:qts?|quarts?)\s+(?:of\s+)?oil\b", text, re.I)
    if m:
        out["oil_added_qt"] = float(m[1])
    return out


def _fill(flight: dict) -> dict:
    """Use the remarks for whatever its own fields leave blank."""
    for k, v in from_remarks(flight["remarks"]).items():
        if flight.get(k) is None:
            flight[k] = v
            if k.endswith("_end"):
                flight.setdefault("read_from_remarks", []).append(k)
    return flight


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
            "hobbs_start": _num(get(r, "HobbsStart")) or None,  # ForeFlight exports blank readings as 0.0
            "hobbs_end": _num(get(r, "HobbsEnd")) or None,
            "tach_start": _num(get(r, "TachStart")) or None,
            "tach_end": _num(get(r, "TachEnd")) or None,
            "oil_added_qt": _num(get(r, oil_col)) if oil_col else None,
            "fuel_added_gal": _num(get(r, fuel_col)) if fuel_col else None,
            "landings": int(landings) if landings is not None else None,
            "remarks": get(r, "PilotComments") or None,
        }
        flight["source"] = "foreflight_csv"
        flight["source_key"] = source_key(tail, d, flight["route_from"], flight["route_to"],
                                          flight["time_out"], flight["total_time"])
        out.append(_fill(flight))
    return out


def approved(entries: list[dict]) -> list[dict]:
    """Connector entries ready to import, oldest first. Drafts wait until they're approved in ForeFlight."""
    return [from_connector(e) for e in sorted(entries, key=lambda e: e.get("date") or "")
            if e.get("logbook_entry_id") and e.get("date") and e.get("status") != "draft"]


def listed(entries: list[dict]) -> dict[str, str]:
    """Which aircraft each connector entry is for, drafts included: source_key -> tail."""
    return {"ff:" + e["logbook_entry_id"]: (e.get("aircraft") or {}).get("tail_number") or "" for e in entries if e.get("logbook_entry_id")}


def from_connector(entry: dict) -> dict:
    """Map one entry from the ForeFlight connector's list_logbook_entries."""
    route = entry.get("route") or {}
    ac = entry.get("aircraft") or {}
    custom = {(_custom_name(k) if isinstance(k, str) else k): v
              for k, v in (entry.get("custom_fields") or {}).items()} if isinstance(entry.get("custom_fields"), dict) else {}
    oil = next((v for k, v in custom.items() if OIL_FIELD.search(str(k))), None)
    landings = sum(e.get("count", 0) for e in entry.get("events", []) if e.get("type") == "landing") or None
    return _fill({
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
    })
