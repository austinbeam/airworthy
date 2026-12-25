"""Planned flights from ForeFlight, fuel records from burnplan, and the calendar feed built from them."""
from __future__ import annotations

import os
import re
import secrets
import urllib.parse
from datetime import date, datetime, timedelta, timezone

from . import db

BURNPLAN_URL = os.environ.get("BURNPLAN_URL", "https://austinbeam.github.io/burnplan/")
KEEP_UNFLOWN = timedelta(days=7)  # how long a past plan waits for its logbook entry before it leaves the calendar


def _ident(airport: str | None) -> str:
    """KABC and ABC are the same airport."""
    a = (airport or "").strip().upper()
    return a[1:] if len(a) == 4 and a.startswith("K") else a


def _utc(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"'{text}' needs a time zone, such as Z")
    return t.astimezone(timezone.utc).replace(microsecond=0)


# --- planned flights -------------------------------------------------------

def from_connector(p: dict) -> dict:
    """Map one entry from the ForeFlight connector's list_flights."""
    dep = p["departure_time"]
    departs = _utc(dep["instant_utc"])
    seconds = p.get("flight_time_seconds")
    fuel = ((p.get("fuel") or {}).get("total_with_taxi") or {})
    return {
        "plan_id": p["flight_plan_id"],
        "tail": ((p.get("aircraft") or {}).get("aircraft_tail_number") or "").upper(),
        "date": dep.get("local_date") or departs.date().isoformat(),
        "local_time": dep.get("local_time_24"),
        "route_from": p.get("from"),
        "route_to": p.get("to"),
        "route": p.get("route"),
        "rules": p.get("flight_rules"),
        "altitude": p.get("cruise_altitude_ft"),
        "departs": departs.isoformat(),
        "arrives": (departs + timedelta(seconds=seconds or 3600)).isoformat(),
        "ete_min": round(seconds / 60) if seconds else None,
        "fuel_gal": round(fuel["value"], 1) if fuel.get("unit") == "GALLONS" and fuel.get("value") else None,
    }


def save(conn, plans: list[dict], complete_from: str | None = None) -> dict:
    """Add or update planned flights. With complete_from, plans at or after that time that aren't listed were deleted."""
    n = {"added": 0, "updated": 0, "removed": 0}
    for p in plans:
        known = conn.execute("SELECT id FROM planned_flights WHERE plan_id = ?", (p["plan_id"],)).fetchone()
        cols = list(p)
        conn.execute(f"INSERT INTO planned_flights ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                     f"ON CONFLICT (plan_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols)}", [p[c] for c in cols])
        n["updated" if known else "added"] += 1
    if complete_from:
        start = _utc(complete_from).isoformat()
        keep = {p["plan_id"] for p in plans}
        for r in conn.execute("SELECT id, plan_id FROM planned_flights WHERE departs >= ?", (start,)).fetchall():
            if r["plan_id"] not in keep:
                conn.execute("DELETE FROM planned_flights WHERE id = ?", (r["id"],))
                n["removed"] += 1
    conn.commit()
    return n


def _same_leg(a, b) -> bool:
    return _ident(a["route_from"]) == _ident(b["route_from"]) and _ident(a["route_to"]) == _ident(b["route_to"]) \
        and abs((date.fromisoformat(a["date"]) - date.fromisoformat(b["date"])).days) <= 1


def _pair(left: list, right: list) -> dict[int, dict]:
    """Match legs by route within a day, nearest date first, using each one once. Returns left id -> right row."""
    near = sorted(((abs((date.fromisoformat(a["date"]) - date.fromisoformat(b["date"])).days), a["id"], b["id"], b)
                   for a in left for b in right if _same_leg(a, b)), key=lambda x: x[:3])
    out, used = {}, set()
    for _, a, b, row in near:
        if a not in out and b not in used:
            out[a] = row
            used.add(b)
    return out


def _all(conn, tail: str | None = None) -> list[dict]:
    """Planned flights by departure, each with its logbook flight in 'flown' once it's there."""
    rows = [dict(r) for r in conn.execute("SELECT * FROM planned_flights WHERE ? IS NULL OR tail = ? ORDER BY departs", (tail, tail))]
    for t in {r["tail"] for r in rows}:
        ac = db.aircraft_by_tail(conn, t)
        mine = [r for r in rows if r["tail"] == t]
        flights = conn.execute("SELECT * FROM flights WHERE aircraft_id = ? AND route_to IS NOT NULL AND date >= ?",
                               (ac["id"], (date.fromisoformat(mine[0]["date"]) - timedelta(days=2)).isoformat())).fetchall() if ac else []
        flown = _pair(mine, flights)
        for r in mine:
            r["flown"] = dict(flown[r["id"]]) if r["id"] in flown else None
    return rows


def burnplan_link(p: dict) -> str:
    """Opens burnplan with this flight filled in. The numbers sit after the #, so they never reach a server."""
    q = {"from": p["route_from"], "to": p["route_to"], "ete": p["ete_min"] and f"{p['ete_min'] // 60}:{p['ete_min'] % 60:02d}",
         "fuel": p["fuel_gal"], "tail": p["tail"]}
    return BURNPLAN_URL + "#import?" + urllib.parse.urlencode({k: v for k, v in q.items() if v})


def upcoming(conn, ac, now: datetime | None = None) -> list[dict]:
    """This aircraft's flights that haven't left yet, with what the records say about each departure day."""
    now = now or datetime.now(timezone.utc)
    out = [p for p in _all(conn, ac["tail"]) if _utc(p["departs"]) >= now and not p["flown"]]
    for p in out:
        s = db.status_summary(conn, ac["id"], date.fromisoformat(p["date"]))
        p["check"] = s["ifr"] if p["rules"] == "IFR" else s["vfr"]
        p["burnplan"] = burnplan_link(p)
    return out


# --- fuel used, from burnplan ----------------------------------------------

def save_burns(conn, burns: list[dict]) -> dict:
    """Store fuel used per flight. Sending the same flight again replaces it."""
    n = {"saved": 0, "skipped": 0}
    for b in burns:
        ac = db.aircraft_by_tail(conn, b["tail"])
        if ac is None:
            n["skipped"] += 1
            continue
        old = conn.execute("SELECT * FROM burns WHERE key = ?", (b["key"],)).fetchone()
        if old and old["flight_id"]:
            conn.execute("UPDATE flights SET fuel_used_gal = NULL WHERE id = ? AND fuel_used_gal = ?", (old["flight_id"], old["gallons"]))
        conn.execute("INSERT INTO burns (key, aircraft_id, date, route_from, route_to, gallons, minutes) VALUES (?,?,?,?,?,?,?) "
                     "ON CONFLICT (key) DO UPDATE SET aircraft_id = excluded.aircraft_id, date = excluded.date, route_from = excluded.route_from, "
                     "route_to = excluded.route_to, gallons = excluded.gallons, minutes = excluded.minutes, flight_id = NULL",
                     (b["key"], ac["id"], b["date"], b["route_from"], b["route_to"], b["gallons"], b["minutes"]))
        n["saved"] += 1
    match_burns(conn)
    return n


def match_burns(conn) -> None:
    """Put each fuel record on its logbook flight once both are here."""
    for ac in db.all_aircraft(conn):
        loose = conn.execute("SELECT * FROM burns WHERE aircraft_id = ? AND flight_id IS NULL", (ac["id"],)).fetchall()
        if loose:
            open_ = conn.execute("SELECT * FROM flights WHERE aircraft_id = ? AND route_to IS NOT NULL AND fuel_used_gal IS NULL", (ac["id"],)).fetchall()
            for burn_id, f in _pair(loose, open_).items():
                gal = next(b["gallons"] for b in loose if b["id"] == burn_id)
                conn.execute("UPDATE flights SET fuel_used_gal = ? WHERE id = ?", (gal, f["id"]))
                conn.execute("UPDATE burns SET flight_id = ? WHERE id = ?", (f["id"], burn_id))
    conn.commit()


def parse_burn(text: str) -> dict:
    """One flight from a burnplan link: id~tail~date~from~to~gallons~minutes."""
    parts = text.split("~")
    if len(parts) != 7:
        raise ValueError("That burnplan link is incomplete.")
    key, tail, day, frm, to, gal, mins = (p.strip() for p in parts)
    gallons, minutes = float(gal), round(float(mins or 0))
    if not key or not 0 < gallons < 1000 or not 0 <= minutes < 3000:
        raise ValueError("That burnplan link has a number that doesn't look right.")
    return {"key": key[:80], "tail": tail.upper(), "date": date.fromisoformat(day).isoformat(), "route_from": frm.upper()[:8] or None,
            "route_to": to.upper()[:8] or None, "gallons": round(gallons, 1), "minutes": minutes or None}


# --- calendar --------------------------------------------------------------

FLIGHTS = {"mine": "Aircraft kept here", "all": "Every aircraft I plan in ForeFlight", "off": "No"}
DUE_DATES = {"required": "Only what a rule requires", "all": "Everything with a date", "off": "No"}


def calendar_settings(conn) -> dict:
    secret = db.get_setting(conn, "calendar_secret")
    if not secret:
        secret = secrets.token_hex(20)
        db.set_setting(conn, "calendar_secret", secret)
    return {"secret": secret, "flights": db.get_setting(conn, "calendar_flights", "mine"),
            "due": db.get_setting(conn, "calendar_due", "required")}


def _text(s) -> str:
    s = re.sub(r"[\x00-\x09\x0b-\x1f]", " ", str(s).replace("\r\n", "\n"))
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    """RFC 5545 lines are at most 75 bytes; longer ones continue after a space."""
    out, size = "", 0
    for ch in line:
        n = len(ch.encode())
        if size + n > 74:
            out, size = out + "\r\n ", 1
        out, size = out + ch, size + n
    return out


def feed(conn, now: datetime | None = None) -> str:
    """The iCalendar feed: planned flights, marked flown once logged, and due dates as all-day events."""
    now = now or datetime.now(timezone.utc)
    choice = calendar_settings(conn)
    stamp = lambda t: _utc(t).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//airworthy//EN", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             "X-WR-CALNAME:Flights", "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]

    def event(uid, when, title, detail, place=None, free=False):
        lines.extend(["BEGIN:VEVENT", f"UID:{uid}@airworthy", f"DTSTAMP:{now:%Y%m%dT%H%M%SZ}", *when, f"SUMMARY:{_text(title)}"])
        if detail:
            lines.append(f"DESCRIPTION:{_text(detail)}")
        if place:
            lines.append(f"LOCATION:{_text(place)}")
        lines.extend([f"TRANSP:{'TRANSPARENT' if free else 'OPAQUE'}", "END:VEVENT"])

    if choice["flights"] != "off":
        for p in _all(conn):
            if choice["flights"] == "mine" and db.aircraft_by_tail(conn, p["tail"]) is None:
                continue
            f = p["flown"]
            if not f and _utc(p["departs"]) < now - KEEP_UNFLOWN:
                continue  # planned, but never flown
            title = f"{p['route_from']} to {p['route_to']}, {p['tail']}"
            if f:
                title = "Flown: " + title
                detail = [f"{f['total_time']:g} hours in the logbook" if f["total_time"] else "In the logbook"]
            else:
                detail = [", ".join(x for x in (p["rules"], p["altitude"] and f"{p['altitude']:,} ft",
                                                p["ete_min"] and f"{p['ete_min'] // 60}:{p['ete_min'] % 60:02d} en route",
                                                p["fuel_gal"] and f"{p['fuel_gal']:g} gal") if x),
                          p["route"] and f"Route: {p['route']}", f"Plan the tanks: {burnplan_link(p)}"]
            event(f"plan-{p['plan_id']}", [f"DTSTART:{stamp(p['departs'])}", f"DTEND:{stamp(p['arrives'])}"], title,
                  "\n".join(x for x in detail if x), p["route_from"])

    if choice["due"] != "off":
        def all_day(uid, d, title, detail):
            event(uid, [f"DTSTART;VALUE=DATE:{d:%Y%m%d}", f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}"], title, detail, free=True)
        for ac in db.all_aircraft(conn):
            s = db.status_summary(conn, ac["id"], now.astimezone().date())
            for v in s["views"]:
                if v.due.due_date and (choice["due"] == "all" or v.item["required"]):
                    all_day(f"due-{v.item['id']}", v.due.due_date, f"Due: {v.item['name']}, {ac['tail']}", v.why)
            if s["vor"].due_date:
                all_day(f"vor-{ac['id']}", s["vor"].due_date, f"Last day of the VOR check, {ac['tail']}", "14 CFR 91.171, for IFR")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"
