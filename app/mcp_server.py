"""MCP endpoint so Claude can read status and make entries from chat.

Mounted by app.main at /mcp. Access is checked by app.main's MCPAuth wrapper.
"""
from __future__ import annotations

from datetime import date

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from . import db, foreflight

mcp = MCPServer(
    name="airworthy",
    instructions=(
        "airworthy tracks one owner's aircraft: maintenance items due by date and tach/Hobbs hours, "
        "sign-offs, VOR checks (14 CFR 91.171), oil consumption, squawks and flights. "
        "Call get_status first. Maintenance hours are tach unless an item says hobbs. "
        "Confirm with the user before signing off an item or closing a squawk, and never invent meter readings."
    ),
)

_conn_factory = None


def bind(conn_factory):
    global _conn_factory
    _conn_factory = conn_factory


def _c():
    return _conn_factory()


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


@mcp.tool()
def get_status(tail: str | None = None) -> dict:
    """Current Hobbs/tach, every maintenance item with when it's due, VOR status, oil trend and open squawks."""
    ac = _ac(tail)
    s = db.status_summary(_c(), ac["id"])
    return {
        "tail": ac["tail"], "overall": s["worst"], "hours": s["hours"],
        "items": [_due_dict(it, d) for it, d in s["due_items"]],
        "vor": {"status": s["vor"].status, "good_through": s["vor"].due_date and s["vor"].due_date.isoformat(),
                "last": dict(s["last_vor"]) if s["last_vor"] else None},
        "oil": s["oil"],
        "open_squawks": [dict(q) for q in s["squawks"]],
    }


@mcp.tool()
def sign_off_item(item: str, done_date: str, done_hours: float | None = None, by_whom: str | None = None,
                  notes: str | None = None, next_due_date: str | None = None, next_due_hours: float | None = None,
                  tail: str | None = None) -> dict:
    """Record that a maintenance item was done. item is its name (or part of it) or id.
    done_hours is the tach (or Hobbs for hobbs items) at the time. Items with an interval roll forward;
    items without one (tires, ELT battery, TBO) take next_due_date / next_due_hours."""
    ac = _ac(tail)
    it = _item(ac, item)
    date.fromisoformat(done_date)
    db.sign_off_item(_c(), it["id"], done_date, done_hours, by_whom, notes, next_due_date, next_due_hours)
    now = next(x for x in get_status(ac["tail"])["items"] if x["id"] == it["id"])
    return {"signed_off": it["name"], **now}


@mcp.tool()
def save_item(name: str, interval_months: int | None = None, interval_days: int | None = None,
              interval_hours: float | None = None, meter: str = "tach", category: str = "inspection",
              reference: str | None = None, end_of_month: bool = False, last_done_date: str | None = None,
              last_done_hours: float | None = None, due_date_fixed: str | None = None,
              due_hours_fixed: float | None = None, notes: str | None = None, tail: str | None = None) -> dict:
    """Add a maintenance item (AD, component, inspection), or update the one with this exact name.
    Only the fields you pass are changed on an existing item."""
    ac = _ac(tail)
    c = _c()
    existing = c.execute("SELECT id FROM items WHERE aircraft_id = ? AND lower(name) = lower(?)",
                         (ac["id"], name)).fetchone()
    fields = dict(name=name, interval_months=interval_months, interval_days=interval_days,
                  interval_hours=interval_hours, meter=meter, category=category, reference=reference,
                  end_of_month=1 if end_of_month else 0, last_done_date=last_done_date,
                  last_done_hours=last_done_hours, due_date_fixed=due_date_fixed,
                  due_hours_fixed=due_hours_fixed, notes=notes)
    if existing:
        fields = {k: v for k, v in fields.items() if v is not None and not (k == "end_of_month" and not end_of_month)}
        fields["id"] = existing["id"]
    iid = db.save_item(c, {"aircraft_id": ac["id"], **fields})
    return next(x for x in get_status(ac["tail"])["items"] if x["id"] == iid)


@mcp.tool()
def log_vor_check(check_date: str, method: str, signed_by: str, bearing_error: float | None = None,
                  bearing_error_2: float | None = None, place: str | None = None, notes: str | None = None,
                  tail: str | None = None) -> dict:
    """Log a VOR check. method: VOT, ground checkpoint, airborne checkpoint, airborne radial, or dual VOR."""
    from . import due
    ac = _ac(tail)
    date.fromisoformat(check_date)
    c = _c()
    c.execute("INSERT INTO vor_checks (aircraft_id, date, place, method, bearing_error, bearing_error_2, signed_by, notes) "
              "VALUES (?,?,?,?,?,?,?,?)", (ac["id"], check_date, place, method, bearing_error, bearing_error_2,
                                           signed_by, notes))
    c.commit()
    v = due.vor_status(date.fromisoformat(check_date), date.today())
    return {"within_limits": due.vor_within_limits(method, bearing_error, bearing_error_2),
            "good_through": v.due_date.isoformat() if v.due_date else None, "status": v.status}


@mcp.tool()
def add_squawk(title: str, detail: str | None = None, grounding: bool = False, opened: str | None = None,
               tail: str | None = None) -> dict:
    """Open a squawk. grounding=True if the airplane shouldn't fly until it's fixed."""
    ac = _ac(tail)
    c = _c()
    cur = c.execute("INSERT INTO squawks (aircraft_id, opened, title, detail, grounding) VALUES (?,?,?,?,?)",
                    (ac["id"], opened or date.today().isoformat(), title, detail, 1 if grounding else 0))
    c.commit()
    return {"id": cur.lastrowid, "title": title, "grounding": grounding}


@mcp.tool()
def close_squawk(squawk_id: int, resolution: str, closed: str | None = None, tail: str | None = None) -> dict:
    """Close an open squawk by id (see get_status open_squawks)."""
    ac = _ac(tail)
    c = _c()
    n = c.execute("UPDATE squawks SET closed = ?, resolution = ? WHERE id = ? AND aircraft_id = ? AND closed IS NULL",
                  (closed or date.today().isoformat(), resolution, squawk_id, ac["id"])).rowcount
    c.commit()
    return {"closed": bool(n)}


@mcp.tool()
def log_oil(quarts: float, tach: float | None = None, oil_change: bool = False, added_date: str | None = None,
            notes: str | None = None, tail: str | None = None) -> dict:
    """Log oil added outside a logged flight. oil_change=True for a full change (resets consumption).
    tach defaults to the current tach."""
    ac = _ac(tail)
    c = _c()
    if tach is None:
        tach = db.current_hours(c, ac["id"])["tach"]
    c.execute("INSERT INTO oil_adds (aircraft_id, date, hours, quarts, oil_change, notes) VALUES (?,?,?,?,?,?)",
              (ac["id"], added_date or date.today().isoformat(), tach, quarts, 1 if oil_change else 0, notes))
    c.commit()
    return {"tach": tach, "oil": db.status_summary(c, ac["id"])["oil"]}


@mcp.tool()
def recent_flights(limit: int = 10, tail: str | None = None) -> list[dict]:
    """Most recent flights with Hobbs, tach and oil added."""
    ac = _ac(tail)
    return [dict(r) for r in db.flights(_c(), ac["id"], max(1, min(limit, 200)))]


@mcp.tool()
def import_foreflight_entries(entries: list[dict]) -> dict:
    """Import ForeFlight logbook entries exactly as the ForeFlight connector's list_logbook_entries or
    get_logbook_entry returns them. Safe to repeat: entries already here are updated, not duplicated.
    Entries in aircraft not set up here are skipped."""
    mapped = [foreflight.from_connector(e) for e in entries if e.get("logbook_entry_id") and e.get("date")]
    return db.import_flights(_c(), mapped)


def http_app(allowed_hosts: list[str] | None = None):
    security = TransportSecuritySettings(enable_dns_rebinding_protection=bool(allowed_hosts),
                                         allowed_hosts=allowed_hosts or [], allowed_origins=[])
    return mcp.streamable_http_app(streamable_http_path="/", stateless_http=True, json_response=True,
                                   transport_security=security)
