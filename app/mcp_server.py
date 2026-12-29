"""MCP endpoint so Claude can read status and make entries from chat.

Mounted by app.main at /mcp. Access is checked by app.main's MCPAuth wrapper.
"""
from __future__ import annotations

import functools
from datetime import date, datetime, timedelta, timezone

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from . import actions, advisories, breakdown, costs, db, due, foreflight, library, logbook, plans

mcp = MCPServer(
    name="airworthy",
    instructions=(
        "airworthy tracks one owner's aircraft: maintenance items due by date and tach/Hobbs hours, "
        "sign-offs, VOR checks (14 CFR 91.171), oil consumption, squawks, planned flights and the log of flown flights. "
        "Call get_status first. Maintenance hours are tach unless an item says hobbs. "
        "Maintenance logbooks are scanned pages plus typed-in entries: search_logbook answers history questions, and "
        "next_unread_page with add_logbook_entries types in new scans. "
        "To copy ForeFlight in, call start_foreflight_sync and follow what it returns. "
        "Confirm with the user before signing off an item or closing a squawk, and never invent meter readings."
    ),
)

_c = db.current


def tool(fn):
    """Register a tool that runs with its own database connection."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with db.scope():
            return fn(*args, **kwargs)
    mcp.tool()(run)
    return fn


def _ac(tail: str | None):
    c = _c()
    if tail:
        ac = db.aircraft_by_tail(c, tail)
        if ac is None:
            raise ValueError(f"No aircraft {tail}. Known: {[a['tail'] for a in db.all_aircraft(c)]}")
        return ac
    acs = db.all_aircraft(c)
    if len(acs) != 1:
        raise ValueError(f"Say which aircraft: {[a['tail'] for a in acs]}")
    return acs[0]


def _item(ac, item: str):
    c = _c()
    rows = c.execute("SELECT * FROM items WHERE aircraft_id = ? AND active = 1", (ac["id"],)).fetchall()
    if item.isdigit():
        hit = [r for r in rows if r["id"] == int(item)]
    else:
        hit = [r for r in rows if r["name"].lower() == item.lower()] or \
              [r for r in rows if item.lower() in r["name"].lower()]
    if len(hit) != 1:
        raise ValueError(f"'{item}' matches {len(hit)} items: {[r['name'] for r in hit] or [r['name'] for r in rows]}")
    return hit[0]


def _due_dict(it, d):
    return {"id": it["id"], "name": it["name"], "status": d.status, "meter": it["meter"],
            "due_date": d.due_date and d.due_date.isoformat(), "due_hours": d.due_hours,
            "days_left": d.days_left, "hours_left": d.hours_left, "reasons": d.reasons,
            "last_done_date": it["last_done_date"], "last_done_hours": it["last_done_hours"]}


@tool
def get_status(tail: str | None = None) -> dict:
    """Current Hobbs/tach, every maintenance item with when it's due, VOR status, oil trend and open squawks."""
    ac = _ac(tail)
    s = db.status_summary(_c(), ac["id"])
    return {
        "tail": ac["tail"], "vfr": {"status": s["vfr"].status, "text": s["vfr"].text},
        "ifr": {"status": s["ifr"].status, "text": s["ifr"].text}, "tach_hours_per_month": s["pace"],
        "total_time": {k: {"hours": v["now"], "basis": v["basis"], "stale": v["stale"]} for k, v in s["clocks"].items()},
        "overall": s["worst"], "hours": s["hours"], "flights_since_tach_reading": s["unmetered"],
        "planned_flights": [{k: p[k] for k in ("date", "local_time", "route_from", "route_to", "rules", "burnplan")}
                            | {"records_say": p["check"].text} for p in plans.upcoming(_c(), ac)],
        "items": [{**_due_dict(v.item, v.due), "required": v.item["required"], "summary": v.text,
                   "expected": v.lands and v.lands.isoformat()} for v in s["views"]],
        "vor": {"status": s["vor"].status, "good_through": s["vor"].due_date and s["vor"].due_date.isoformat(),
                "last": dict(s["last_vor"]) if s["last_vor"] else None},
        "oil": s["oil"],
        "open_squawks": [dict(q) for q in s["squawks"]],
    }


@tool
def sign_off_item(item: str, done_date: str, done_hours: float | None = None, by_whom: str | None = None,
                  notes: str | None = None, next_due_date: str | None = None, next_due_hours: float | None = None,
                  tail: str | None = None) -> dict:
    """Record that a maintenance item was done. item is its name (or part of it) or id.
    done_hours is the tach (or Hobbs for hobbs items) at the time. Items with an interval roll forward;
    items without one (tires, ELT battery, TBO) take next_due_date / next_due_hours. A nav database item
    expires with the published cycle in effect on done_date; if the next cycle was loaded early, pass
    the day that one expires as next_due_date."""
    ac = _ac(tail)
    it = _item(ac, item)
    date.fromisoformat(done_date)
    actions.sign_off(_c(), it["id"], done_date, done_hours, by_whom, notes, next_due_date, next_due_hours)
    now = next(x for x in get_status(ac["tail"])["items"] if x["id"] == it["id"])
    return {"signed_off": it["name"], **now}


@tool
def save_item(name: str, interval_months: int | None = None, interval_days: int | None = None,
              interval_hours: float | None = None, meter: str = "tach", category: str = "inspection",
              reference: str | None = None, required: str | None = None, end_of_month: bool = False, last_done_date: str | None = None,
              last_done_hours: float | None = None, due_date_fixed: str | None = None,
              due_hours_fixed: float | None = None, schedule: str | None = None, notes: str | None = None, tail: str | None = None) -> dict:
    """Add a maintenance item (AD, component, inspection), or update the one with this exact name.
    Only the fields you pass are changed on an existing item. required is "vfr" if a rule requires the item
    for any flight, "ifr" if only for IFR; leave it out for recommended limits.
    schedule="nav" makes a GPS nav database item follow the published 28-day cycle dates instead of an interval."""
    if schedule not in (None, "nav"):
        raise ValueError("schedule must be nav")
    if required not in (None, "vfr", "ifr"):
        raise ValueError("required must be vfr or ifr")
    ac = _ac(tail)
    c = _c()
    existing = c.execute("SELECT id FROM items WHERE aircraft_id = ? AND lower(name) = lower(?)",
                         (ac["id"], name)).fetchone()
    fields = dict(name=name, interval_months=interval_months, interval_days=interval_days,
                  interval_hours=interval_hours, meter=meter, category=category, reference=reference,
                  required=required, schedule=schedule,
                  end_of_month=1 if end_of_month else 0, last_done_date=last_done_date,
                  last_done_hours=last_done_hours, due_date_fixed=due_date_fixed,
                  due_hours_fixed=due_hours_fixed, notes=notes)
    if existing:
        fields = {k: v for k, v in fields.items() if v is not None and not (k == "end_of_month" and not end_of_month)}
        fields["id"] = existing["id"]
    actions.save_item(c, ac["id"], fields)
    return next(x for x in get_status(ac["tail"])["items"] if x["name"].lower() == name.lower())


@tool
def log_vor_check(check_date: str, method: str, signed_by: str, bearing_error: float | None = None,
                  bearing_error_2: float | None = None, place: str | None = None, notes: str | None = None,
                  tail: str | None = None) -> dict:
    """Log a VOR check. method: VOT, ground checkpoint, airborne checkpoint, airborne radial, or dual VOR."""
    ac = _ac(tail)
    date.fromisoformat(check_date)
    if method not in due.VOR_MAX_ERROR:
        raise ValueError(f"method must be one of {list(due.VOR_MAX_ERROR)}")
    _, good = actions.log_vor(_c(), ac["id"], check_date, method, signed_by, bearing_error, bearing_error_2, place, notes)
    v = db.status_summary(_c(), ac["id"])["vor"]
    return {"within_limits": good, "good_through": v.due_date.isoformat() if v.due_date else None, "status": v.status}


@tool
def add_squawk(title: str, detail: str | None = None, grounding: bool = False, opened: str | None = None,
               tail: str | None = None) -> dict:
    """Open a squawk. grounding=True if the airplane shouldn't fly until it's fixed."""
    ac = _ac(tail)
    _, sid = actions.add_squawk(_c(), ac["id"], title, detail, grounding, opened)
    return {"id": sid, "title": title, "grounding": grounding}


@tool
def close_squawk(squawk_id: int, resolution: str, closed: str | None = None, tail: str | None = None) -> dict:
    """Close an open squawk by id (see get_status open_squawks)."""
    ac = _ac(tail)
    done = actions.close_squawk(_c(), ac["id"], squawk_id, closed or date.today().isoformat(), resolution)
    return {"closed": done is not None}


@tool
def log_oil(quarts: float, tach: float | None = None, oil_change: bool = False, added_date: str | None = None,
            notes: str | None = None, tail: str | None = None) -> dict:
    """Log oil added outside a logged flight. oil_change=True for a full change (resets consumption).
    tach defaults to the current tach."""
    ac = _ac(tail)
    _, tach = actions.add_oil(_c(), ac["id"], added_date or date.today().isoformat(), quarts, tach, oil_change, notes)
    return {"tach": tach, "oil": db.status_summary(_c(), ac["id"])["oil"]}


@tool
def undo_last() -> dict:
    """Undo the most recent change, whether it was made here or on the web pages. Confirm with the user first."""
    c = _c()
    r = c.execute("SELECT * FROM undo ORDER BY id DESC LIMIT 1").fetchone()
    return {"undone": r["label"] if r and db.undo(c, r["id"]) else None}


@tool
def recent_flights(limit: int = 10, pilot: str | None = None, tail: str | None = None) -> list[dict]:
    """The flight log: most recent flown flights with pilot, Hobbs, tach and oil added, for one pilot if named. Planned flights are in get_status."""
    ac = _ac(tail)
    pid = None
    if pilot:
        pid = next((p["id"] for p in db.pilots(_c(), ac["id"]) if p["name"].lower() == pilot.strip().lower()), None)
        if pid is None:
            raise ValueError("No pilot by that name. See list_pilots.")
    return [dict(r) for r in db.flights(_c(), ac["id"], max(1, min(limit, 200)), pid)]


@tool
def add_flight(flight_date: str, pilot: str | None = None, tach_end: float | None = None, hobbs_end: float | None = None,
               route_from: str | None = None, route_to: str | None = None, total_time: float | None = None,
               tach_start: float | None = None, hobbs_start: float | None = None, oil_added_qt: float | None = None,
               fuel_added_gal: float | None = None, remarks: str | None = None, tail: str | None = None) -> dict:
    """Add a flown flight that won't be in the owner's ForeFlight logbook, such as a mechanic's test flight or one someone else flew.
    If the owner flew it and logs it in ForeFlight, it comes over from there instead. Check recent_flights first so it isn't added twice.
    Leave out pilot only when the owner flew it; use a name from list_pilots if it's the same person. Ask what the tach read at shutdown
    if they didn't say; never estimate a reading. If they don't know it, add the flight without it. Oil given here is recorded with
    the flight, so don't also call log_oil. undo_last takes it back."""
    ac = _ac(tail)
    actions.add_flight(_c(), ac["id"], dict(
        date=date.fromisoformat(flight_date).isoformat(), pilot=pilot, route_from=route_from, route_to=route_to, total_time=total_time,
        tach_start=tach_start, tach_end=tach_end, hobbs_start=hobbs_start, hobbs_end=hobbs_end,
        oil_added_qt=oil_added_qt, fuel_added_gal=fuel_added_gal, remarks=remarks))
    who = _c().execute("SELECT p.name FROM flights f LEFT JOIN pilots p ON p.id = f.pilot_id ORDER BY f.id DESC LIMIT 1").fetchone()[0]
    return {"added": flight_date, "pilot": who, "hours": db.current_hours(_c(), ac["id"]), "tach_reading_needed": db.unmetered(_c(), ac["id"])}


@tool
def set_pilot(flight_id: int, pilot: str, tail: str | None = None) -> dict:
    """Change who flew a flight. flight_id is the id from recent_flights."""
    ac = _ac(tail)
    if actions.set_pilot(_c(), ac["id"], flight_id, pilot) is None:
        raise ValueError("No such flight.")
    return {"flight_id": flight_id, "pilot": pilot}


@tool
def split_flight(flight_id: int, hobbs: float, tach: float | None = None, first_pilot: str | None = None, second_pilot: str | None = None,
                 first_from: str | None = None, first_to: str | None = None, second_from: str | None = None, second_to: str | None = None,
                 second_date: str | None = None, first_remarks: str | None = None, second_remarks: str | None = None, tail: str | None = None) -> dict:
    """Split one flight-log entry that covers several legs, for example when different people flew them, at the Hobbs reading between them.
    Total hours don't change. Don't add a leg with add_flight if its hours are already in an entry; split that entry. Anything left out
    is copied from the original. Leave tach out if it wasn't recorded; never estimate it. undo_last takes it back."""
    ac = _ac(tail)
    _, new = actions.split_flight(
        _c(), ac["id"], flight_id, hobbs, tach, dict(pilot=first_pilot, route_from=first_from, route_to=first_to, remarks=first_remarks),
        dict(pilot=second_pilot, route_from=second_from, route_to=second_to, remarks=second_remarks,
             date=date.fromisoformat(second_date).isoformat() if second_date else None))
    return {"first": flight_id, "second": new}


@tool
def list_pilots(tail: str | None = None) -> list[dict]:
    """Everyone who has flown the airplane, with their flights and hours in it. The default pilot is the owner."""
    return db.pilots(_c(), _ac(tail)["id"])


@tool
def log_meters(tach: float | None = None, hobbs: float | None = None, reading_date: str | None = None, tail: str | None = None) -> dict:
    """Record the tach and/or Hobbs as they read now (or on reading_date), when a flight came over without them."""
    ac = _ac(tail)
    day = date.fromisoformat(reading_date).isoformat() if reading_date else date.today().isoformat()
    _, where = actions.log_meters(_c(), ac["id"], day, tach, hobbs)
    return {**where, "hours": db.current_hours(_c(), ac["id"])}


@tool
def start_foreflight_sync() -> dict:
    """Start here to copy ForeFlight into airworthy. Returns what to fetch from the ForeFlight connector and where to put it."""
    last = db.get_setting(_c(), "foreflight_synced")
    since = date.fromisoformat(last[:10]) - timedelta(days=90) if last else date.today() - timedelta(days=365)
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "last_synced": last, "aircraft": [a["tail"] for a in db.all_aircraft(_c())],
        "steps": [
            f"1. ForeFlight list_logbook_entries with start_date {since.isoformat()} and status approved. Read every page.",
            f"2. import_foreflight_entries with those entries and complete_from {since.isoformat()}, but only if you read every page. "
            "You can leave out passenger_details, people and airports.",
            f"3. ForeFlight list_flights with departure_start {now}. Read every page.",
            f"4. save_planned_flights with those flights and complete_from {now}, even if there are none, so deleted plans go away.",
            "5. If the result lists flights no longer in ForeFlight, tell the user and ask, for each one, whether the airplane still flew it. "
            "They choose under More > Flight log. Don't decide for them.",
            "6. If the result says a tach reading is needed, tell the user which flights and ask for the tach (log_meters). Never estimate it.",
        ]}


@tool
def save_planned_flights(flights: list[dict], complete_from: str | None = None) -> dict:
    """Save planned flights as the ForeFlight connector's list_flights returns them. They go on the calendar feed.
    Each needs flight_plan_id, from, to, departure_time, flight_time_seconds and aircraft.aircraft_tail_number;
    route, flight_rules, cruise_altitude_ft and fuel are used if present. Pass complete_from (the departure_start you
    listed with) only if this is every flight from then on: plans missing from the list are then removed."""
    return plans.save(_c(), [plans.from_connector(p) for p in flights], complete_from)


@tool
def import_foreflight_entries(entries: list[dict], complete_from: str | None = None) -> dict:
    """Import ForeFlight logbook entries exactly as the ForeFlight connector's list_logbook_entries or
    get_logbook_entry returns them. Safe to repeat: entries already here are updated, not duplicated.
    Entries in aircraft not set up here, and drafts, are skipped. These are flown flights; plans go to save_planned_flights.
    Pass complete_from (the start_date you listed with, YYYY-MM-DD) only if this is every entry since then: flights whose
    entry is missing are then flagged for the owner to keep or remove. Their hours count until the owner removes them."""
    out = db.import_flights(_c(), foreflight.approved(entries))
    if complete_from:
        db.flag_gone(_c(), foreflight.listed(entries), complete_from)
    db.set_setting(_c(), "foreflight_synced", datetime.now().isoformat(timespec="minutes"))
    plans.match_burns(_c())
    need = {a["tail"]: u for a in db.all_aircraft(_c()) if (u := db.unmetered(_c(), a["id"]))}
    gone = {a["tail"]: [{k: f[k] for k in ("date", "route_from", "route_to", "total_time")} for f in g]
            for a in db.all_aircraft(_c()) if (g := db.gone_flights(_c(), a["id"]))}
    return {**out, "tach_reading_needed": need, "no_longer_in_foreflight": gone}


def http_app(allowed_hosts: list[str] | None = None):
    security = TransportSecuritySettings(enable_dns_rebinding_protection=bool(allowed_hosts),
                                         allowed_hosts=allowed_hosts or [], allowed_origins=[])
    return mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True,
                                   transport_security=security)


# --- logbook ---------------------------------------------------------------

def _entry_dict(e):
    return {"id": e["id"], "book": e["book"], "date": e["date"], "tach": e["tach"], "total_time": e["total_time"], "text": e["text"],
            "signed_by": e["signed_by"], "check_note": e["check_note"], "file_id": e["file_id"], "page": e["page"],
            "items": [i["name"] for i in e["items"]], "broken_down": e["parsed"]["done"], "title": e["parsed"]["title"],
            "summary": e["summary"], "system": e["system"], "hobbs": e["hobbs"], **{k: e["parsed"][k] for k in breakdown.KEYS}}


@tool
def search_logbook(words: str = "", book: str = "", tail: str | None = None, limit: int = 30) -> list[dict]:
    """Find maintenance logbook entries containing every word, newest first. book: airframe, engine, propeller or avionics."""
    return [_entry_dict(e) for e in logbook.search(_c(), _ac(tail)["id"], words, book, min(limit, 200))]


@tool
def next_unread_page(tail: str | None = None) -> list:
    """The next scanned logbook page nobody has typed in, as an image, with the item names it could be linked to."""
    ac = _ac(tail)
    waiting = logbook.unread(_c(), ac["id"])
    if not waiting:
        return ["Every logbook page has been read."]
    f, pages = waiting[0]
    names = [r["name"] for r in _c().execute("SELECT name FROM items WHERE aircraft_id = ? AND active = 1", (ac["id"],))]
    note = (f"File {f['id']} ({f['title']}, {f['book'] or 'airframe'} logbook), page {pages[0]} of {f['pages']}. "
            f"{sum(len(p) for _, p in waiting)} pages left. Type in each entry with add_logbook_entries, exactly as written, and break it down as that tool describes. Use "
            f"check_note for anything you can't read with confidence, and never guess a date or a time. Items: {names}")
    return [note, Image(data=library.page_image(f, pages[0], 1600).read_bytes(), format="jpeg")]


@tool
def add_logbook_entries(entries: list[dict], file_id: int | None = None, page: int | None = None, tail: str | None = None) -> dict:
    """Save entries typed in from a logbook page and mark the page as read. Pass an empty list for a page with none.

    Each entry: text (required), date (YYYY-MM-DD), tach, total_time, signed_by, book, check_note (what was hard to read),
    items (names of the maintenance items it backs up). This never changes a due date; use sign_off_item for that.

    Also break each entry down, using only what the text says:
    title (a few plain words, like "Oil change and new spark plugs"), summary (one short line for what the title leaves out),
    system (inspection, engine, propeller, fuel, gear, controls, electrical, avionics, cabin or airframe; inspection for
    annual and 100-hour entries), hobbs, work ([{head, text}], head being Inspection, Servicing, Repairs, Replaced, Installed,
    ADs and so on), parts ([{name, pn, sn}], parts fitted, with numbers exactly as written) and tests ([{label, value}], such
    as {"label": "Cyl 1", "value": "76/80"}).
    """
    ac = _ac(tail)
    f = None
    if file_id:
        f = _c().execute("SELECT * FROM files WHERE id = ? AND aircraft_id = ?", (file_id, ac["id"])).fetchone()
        if f is None or not page or not 1 <= page <= f["pages"]:
            raise ValueError("No such file or page")
    ready = []
    for e in entries:
        if not (e.get("text") or "").strip():
            raise ValueError("Every entry needs text")
        book = e.get("book") or (f and f["book"]) or "airframe"
        if book not in library.BOOKS:
            raise ValueError(f"book must be one of {list(library.BOOKS)}")
        fields = {**e, **breakdown.clean(e), "date": date.fromisoformat(e["date"]).isoformat() if e.get("date") else None, "book": book,
                  "file_id": file_id, "page": page}
        ready.append((fields, [_item(ac, n)["id"] for n in e["items"]] if "items" in e else None))
    ids = [actions.save_entry(_c(), ac["id"], fields, None, items)[1] for fields, items in ready]
    if f:
        logbook.mark_read(_c(), file_id, page)
        _c().commit()
    return {"entry_ids": ids, "pages_left": sum(len(p) for _, p in logbook.unread(_c(), ac["id"]))}


@tool
def break_down_entry(entry_id: int, title: str, system: str, summary: str | None = None, hobbs: float | None = None,
                     work: list[dict] | None = None, parts: list[dict] | None = None, tests: list[dict] | None = None,
                     tail: str | None = None) -> dict:
    """Add or replace the breakdown of an entry that's already saved (search_logbook shows broken_down: false when it has none).

    Fields are the same as in add_logbook_entries. The entry's own wording isn't changed.
    """
    if _c().execute("SELECT 1 FROM log_entries WHERE id = ? AND aircraft_id = ?", (entry_id, _ac(tail)["id"])).fetchone() is None:
        raise ValueError("No such entry")
    actions.break_down(_c(), entry_id, dict(title=title, system=system, summary=summary, hobbs=hobbs, work=work, parts=parts, tests=tests))
    return {"saved": True}


# --- costs and ADs ---------------------------------------------------------

@tool
def log_expense(category: str, amount: float, expense_date: str | None = None, vendor: str | None = None, notes: str | None = None,
                monthly: bool = False, tail: str | None = None) -> dict:
    """Record a cost. category: fuel, maintenance, hangar, insurance, subscriptions, other or upgrade. monthly repeats it."""
    if category not in costs.CATEGORIES:
        raise ValueError(f"category must be one of {list(costs.CATEGORIES)}")
    day = date.fromisoformat(expense_date).isoformat() if expense_date else date.today().isoformat()
    actions.add_expense(_c(), _ac(tail)["id"], day, category, amount, vendor, notes, monthly)
    return {"saved": True}


@tool
def list_ads(status: str = "new", tail: str | None = None) -> list[dict]:
    """Airworthiness directives by status: new, earlier (not reviewed), applies, done, not_applicable, superseded, or all."""
    return [{k: n[k] for k in ("id", "ad_number", "title", "abstract", "url", "published", "status", "note")}
            | {"proposed": bool(n["proposed"]), "tracked_by": n["item"] and n["item"]["name"]}
            for n in advisories.notices(_c(), _ac(tail)["id"]) if status in ("all", n["status"])]


@tool
def answer_ad(ad_id: int, status: str, note: str | None = None, tail: str | None = None) -> dict:
    """Record whether an AD applies: applies, done, not_applicable or superseded, with the reason in note.

    Read the AD's own applicability (model, serial numbers, installed parts) and confirm with the user first."""
    if status not in advisories.STATUSES:
        raise ValueError(f"status must be one of {list(advisories.STATUSES)}")
    _, item_id = actions.answer_ad(_c(), _ac(tail)["id"], ad_id, status, note)
    return {"saved": True, "new_item_id": item_id}
