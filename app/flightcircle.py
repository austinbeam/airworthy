"""One-time import of a Flight Circle export bundle.

Usage:
    python -m app.flightcircle /path/to/exports [--tail N12345] [--db /data/tracker.db]

Point it at a folder of Flight Circle CSV exports. Each file is recognised by
its header row, so the file names don't matter:

- Flights report        (Check-in Date, Tach-Out, Hobbs-Out, ...) -> flights
- Service Tracking      (Date, Service, Value, Last Tach)         -> oil added
- Maintenance export    (Reminder, Next Meter, Due Date, ...)     -> items
- Squawks export        (Created, Status, Description, ...)       -> squawks
- Aircraft report       (Hobbs, Tach, ...)                        -> current meters

Reservations, sales and payments are partnership billing and aren't imported.
Running it twice is safe: everything is keyed so it updates instead of duplicating.
"""
from __future__ import annotations

import argparse
import csv
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db

# Known intervals for Flight Circle reminder names, so sign-offs roll forward
# here. Matching is by case-insensitive substring of the reminder name.
KNOWN = [
    ("annual", dict(name="Annual inspection", reference="14 CFR 91.409(a)", required="vfr", interval_months=12, end_of_month=1, warn_days=45)),
    ("registration", dict(name="Registration renewal", reference="14 CFR 47.40", required="vfr", interval_months=84, end_of_month=1, warn_days=120)),
    ("pitot", dict(name="Pitot-static / altimeter (IFR)", reference="14 CFR 91.411", required="ifr", interval_months=24, end_of_month=1, warn_days=60)),
    ("transponder", dict(name="Transponder check", reference="14 CFR 91.413", required="vfr", interval_months=24, end_of_month=1, warn_days=60)),
    ("elt battery", dict(name="ELT battery", reference="14 CFR 91.207(c)", required="vfr")),
    ("oil change", dict(name="Oil change", interval_hours=50, interval_months=4, warn_hours=5, warn_days=14)),
    ("spark plug", dict(name="Spark plugs", interval_hours=400)),
    ("magneto 500hr - left", dict(name="Magneto 500 hr, left", interval_hours=500)),
    ("magneto 500hr - right", dict(name="Magneto 500 hr, right", interval_hours=500)),
    ("database", dict(name="Nav database update", interval_days=28, warn_days=7)),
    ("78-23-01", dict(name="AD 78-23-01 fuel drain door", category="ad", required="vfr", reference="AD 78-23-01", interval_hours=100)),
    ("2015-19-07", dict(name="AD 2015-19-07 fuel injector lines", category="ad", required="vfr", reference="AD 2015-19-07", interval_hours=110)),
    ("2013-02-13", dict(name="AD 2013-02-13 stabilator", category="ad", required="vfr", reference="AD 2013-02-13", interval_months=84, end_of_month=1, interval_hours=2000)),
    ("2020-24-05", dict(name="AD 2020-24-05 wing spar corrosion", category="ad", required="vfr", reference="AD 2020-24-05", interval_months=84, end_of_month=1)),
    ("engine tbo", dict(name="Engine TBO", category="component")),
    ("mains tire", dict(name="Main tires", category="component")),
    ("nose tire", dict(name="Nose tire", category="component")),
]

OIL_CHANGE_NOTE = re.compile(r"oil change|changed oil|oil changed", re.I)
CLOSED_STATUSES = ("verified and repaired", "acceptable", "unable to verify", "deferred", "closed")


def _num(v):
    v = (v or "").replace(",", "").strip()
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _mdy(v):
    v = (v or "").strip().split(" ")[0]
    if not v:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def _fc_due(v):
    """Flight Circle shows month-end due dates as the 1st of the next month."""
    d = _mdy(v)
    return d - timedelta(days=1) if d and d.day == 1 else d


def read(path: Path) -> tuple[list[str], list[dict]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        r = csv.DictReader(f)
        return [h.strip() for h in (r.fieldnames or [])], [{k.strip(): (v or "") for k, v in row.items() if k} for row in r]


def kind(header: list[str]) -> str | None:
    h = set(header)
    if {"Check-in Date", "Tach-Out", "Hobbs-Out", "Depart Date"} <= h:  # not the reservations export
        return "flights"
    if {"Service", "Value", "Last Tach"} <= h:
        return "service"
    if {"Reminder", "Next Meter", "Due Date"} <= h:
        return "maintenance"
    if {"Created", "Status", "Description"} <= h:
        return "squawks"
    if {"Hobbs", "Tach", "Total Tach"} <= h:
        return "aircraft"
    return None


def import_flights(conn, aid, rows, tail):
    counts = {"added": 0, "updated": 0, "unchanged": 0}
    oil_changes = []
    for r in rows:
        if r.get("Tail Number", tail).upper() != tail:
            continue
        checkin = r["Check-in Date"].strip()
        if not checkin:
            continue
        depart = (r.get("Depart Date") or checkin).split(" ")[0]
        pilot = (r.get("User") or "").strip()
        maint = (r.get("Reservation Type") or "").lower() == "maintenance"
        notes = " ".join(x for x in [r.get("Public Notes", "").strip(), r.get("Private Notes", "").strip()] if x)
        remarks = "; ".join(x for x in [("Maintenance" if maint else pilot), notes] if x)
        f = dict(
            source="flightcircle", source_key="fc:" + checkin,
            date=depart, route=(r.get("Route") or "").strip() or None,
            total_time=_num(r.get("Hobbs Total")),
            hobbs_start=_num(r.get("Hobbs-Out")), hobbs_end=_num(r.get("Hobbs-In")),
            tach_start=_num(r.get("Tach-Out")), tach_end=_num(r.get("Tach-In")),
            remarks=remarks or None,
        )
        counts[db.upsert_flight(conn, aid, f)] += 1
        if maint and OIL_CHANGE_NOTE.search(notes):
            oil_changes.append((depart, f["tach_start"]))
    return counts, oil_changes


def import_oil(conn, aid, rows, tail, oil_changes):
    """Oil added comes only from Service Tracking, so it isn't counted twice with the flights report."""
    conn.execute("DELETE FROM oil_adds WHERE aircraft_id = ? AND notes LIKE 'Flight Circle%'", (aid,))
    n = 0
    for r in rows:
        if r.get("Tail Number", tail).upper() != tail or r["Service"].strip() != "Oil Added":
            continue
        q = _num(r["Value"])
        d = _mdy(r["Date"])
        tach = _num(r["Last Tach"])
        if not q or d is None:
            continue
        # Oil put in as part of an oil change, within a few days of it, isn't makeup oil.
        if tach is not None and any(t is not None and 0 <= t - tach <= 1.0
                                    and abs((date.fromisoformat(cd) - d).days) <= 3 for cd, t in oil_changes):
            continue
        conn.execute("INSERT INTO oil_adds (aircraft_id, date, hours, quarts, oil_change, notes) VALUES (?,?,?,?,0,?)",
                     (aid, d.isoformat(), tach, q, f"Flight Circle ({r.get('User', '').strip()})"))
        n += 1
    for d, tach in oil_changes:
        conn.execute("INSERT INTO oil_adds (aircraft_id, date, hours, quarts, oil_change, notes) VALUES (?,?,?,?,1,?)",
                     (aid, d, tach, 0, "Flight Circle: oil change from maintenance notes"))
    return n


def import_items(conn, aid, rows, tail):
    seen = []
    for r in rows:
        if r.get("Tail#", tail).upper() != tail:
            continue
        name = r["Reminder"].strip()
        if "vor" in name.lower():
            continue  # becomes a VOR check record instead
        spec = next((dict(s) for k, s in KNOWN if k in name.lower()), None) or {"name": name}
        spec.setdefault("category", "ad" if r.get("Source") == "Airworthiness Directive" else
                        "component" if r.get("Category") == "Engine" else "inspection")
        src = (r.get("Source Reference URL") or "").strip()
        spec["notes"] = "Imported from Flight Circle" + (f". {src}" if src else "")
        last_date = _mdy(r.get("Last Date"))
        due_date = _fc_due(r.get("Due Date"))
        next_meter = _num(r.get("Next Meter"))
        spec["last_done_date"] = last_date.isoformat() if last_date else None
        if spec.get("interval_hours") and next_meter is not None:
            spec["last_done_hours"] = round(next_meter - spec["interval_hours"], 2)
        elif next_meter is not None:
            spec["due_hours_fixed"] = next_meter
        if due_date and not (last_date and (spec.get("interval_months") or spec.get("interval_days"))):
            spec["due_date_fixed"] = due_date.isoformat()
        # Replace a default item of the same name, or update an earlier import.
        existing = conn.execute("SELECT id FROM items WHERE aircraft_id = ? AND name = ?", (aid, spec["name"])).fetchone()
        if spec["category"] == "ad":
            spec.setdefault("required", "vfr")
        # Once it's been signed off here, this record is newer than Flight Circle's.
        if existing and conn.execute("SELECT 1 FROM item_log WHERE item_id = ?", (existing["id"],)).fetchone():
            continue
        db.save_item(conn, {"aircraft_id": aid, "id": existing["id"] if existing else None, **spec})
        seen.append(spec["name"])
    return seen


def import_squawks(conn, aid, rows, tail):
    n = 0
    for r in rows:
        if r.get("Tail Number", tail).upper() != tail:
            continue
        opened = (r["Created"] or "").split(" ")[0]
        desc = r["Description"].strip()
        title = desc.split(". ")[0][:120]
        status = r["Status"].strip()
        closed = opened if any(k in status.lower() for k in CLOSED_STATUSES) else None
        resolution = "; ".join(x for x in [status, r.get("Actions Taken", "").strip()] if x)
        detail = f"{desc}\n\nReported by {r.get('User', '').strip()} in Flight Circle."
        exists = conn.execute("SELECT id FROM squawks WHERE aircraft_id = ? AND opened = ? AND title = ?",
                              (aid, opened, title)).fetchone()
        if exists:
            continue
        conn.execute("INSERT INTO squawks (aircraft_id, opened, title, detail, grounding, closed, resolution) "
                     "VALUES (?,?,?,?,0,?,?)", (aid, opened, title, detail, closed, resolution or None))
        n += 1
    return n


def import_vor(conn, aid, rows, tail):
    """Flight Circle keeps the VOR check as a reminder; bring the last one over as a check record."""
    for r in rows:
        if "vor" in r["Reminder"].lower() and _mdy(r.get("Last Date")):
            d = _mdy(r["Last Date"]).isoformat()
            if not conn.execute("SELECT 1 FROM vor_checks WHERE aircraft_id = ? AND date = ?", (aid, d)).fetchone():
                conn.execute("INSERT INTO vor_checks (aircraft_id, date, method, signed_by, notes) VALUES (?,?,?,?,?)",
                             (aid, d, "unknown", "Flight Circle", "Imported; method and error not recorded there"))
            return d
    return None


def import_airframe_time(conn, aid, rows, tail):
    """Carry over total airframe time, which Flight Circle advances with the Hobbs."""
    rows = [r for r in rows if r.get("Tail Number", "").upper() == tail and _num(r.get("TTAF-In")) and _num(r.get("Hobbs-In"))]
    if not rows or conn.execute("SELECT 1 FROM clocks WHERE aircraft_id = ? AND component = 'airframe'", (aid,)).fetchone():
        return None
    last = max(rows, key=lambda r: r["Check-in Date"])
    total = _num(last["TTAF-In"])
    db.set_clock(conn, aid, "airframe", total, "hobbs", _num(last["Hobbs-In"]), "since new")
    return total


def run(folder: Path, tail: str, conn) -> dict:
    tail = tail.upper()
    files = {}
    for p in sorted(folder.iterdir()):
        if p.suffix.lower() != ".csv":
            continue
        header, rows = read(p)
        k = kind(header)
        if k and k not in files:
            files[k] = rows
    report = {"files": sorted(files)}
    ac = db.aircraft_by_tail(conn, tail)
    meters = {}
    for r in files.get("aircraft", []):
        if r.get("Tail #", "").upper() == tail:
            meters = {"hobbs": _num(r["Hobbs"]), "tach": _num(r["Tach"])}
    if ac is None:
        aid = db.create_aircraft(conn, tail, hobbs_base=meters.get("hobbs"), tach_base=meters.get("tach"))
    else:
        aid = ac["id"]
        if meters:
            conn.execute("UPDATE aircraft SET hobbs_base = ?, tach_base = ? WHERE id = ?",
                         (meters["hobbs"], meters["tach"], aid))
    oil_changes = []
    if "flights" in files:
        report["flights"], oil_changes = import_flights(conn, aid, files["flights"], tail)
        report["airframe_total"] = import_airframe_time(conn, aid, files["flights"], tail)
    if "service" in files:
        report["oil_adds"] = import_oil(conn, aid, files["service"], tail, oil_changes)
        report["oil_changes"] = len(oil_changes)
    if "maintenance" in files:
        report["items"] = import_items(conn, aid, files["maintenance"], tail)
        report["vor"] = import_vor(conn, aid, files["maintenance"], tail)
    if "squawks" in files:
        report["squawks"] = import_squawks(conn, aid, files["squawks"], tail)
    conn.commit()
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", type=Path)
    ap.add_argument("--tail", required=True)
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    conn = db.connect(a.db)
    for k, v in run(a.folder, a.tail, conn).items():
        print(f"{k}: {v}")


if __name__ == "__main__":
    main()
