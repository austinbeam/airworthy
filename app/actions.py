"""Every change someone can make, from the pages or from Claude. Each one can be undone."""
from __future__ import annotations

from datetime import date

from . import db, due, insights


def _when(d: date) -> str:
    return insights.day(d, date.today())


def sign_off(conn, item_id: int, done_date: str, done_hours=None, by_whom=None, notes=None,
             next_due_date=None, next_due_hours=None) -> int:
    was = db.before(conn, "items", item_id)
    log_id = db.sign_off_item(conn, item_id, done_date, done_hours, by_whom, notes, next_due_date, next_due_hours)
    it = dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
    d = due.item_due(it, date.today(), db.current_hours(conn, it["aircraft_id"]))
    parts = ([_when(d.due_date)] if d.due_date else []) + ([f"{d.due_hours:.1f} {it['meter']}"] if d.due_hours is not None else [])
    label = f"{it['name']} saved." + (f" Next {' or '.join(parts)}." if parts else "")
    return db.record_undo(conn, label, [was, db.added("item_log", log_id)])


def save_item(conn, aircraft_id: int, fields: dict) -> int:
    was = db.before(conn, "items", fields["id"]) if fields.get("id") else None
    item_id = db.save_item(conn, {"aircraft_id": aircraft_id, **fields})
    return db.record_undo(conn, f"{fields['name']} saved.", [was or db.added("items", item_id)])


def log_vor(conn, aircraft_id: int, check_date: str, method: str, signed_by: str, error=None, error_2=None,
            place=None, notes=None) -> tuple[int, bool | None]:
    cur = conn.execute("INSERT INTO vor_checks (aircraft_id, date, place, method, bearing_error, bearing_error_2, "
                       "signed_by, notes) VALUES (?,?,?,?,?,?,?,?)",
                       (aircraft_id, check_date, place, method, error, error_2, signed_by, notes))
    good = due.vor_within_limits(method, error, error_2)
    if good is False:
        label = "Failed VOR check logged. It doesn't renew the 30 days."
    else:
        through = due.vor_status(date.fromisoformat(check_date), date.today()).due_date
        label = f"VOR check logged. Good through {_when(through)}."
    return db.record_undo(conn, label, [db.added("vor_checks", cur.lastrowid)]), good


def add_oil(conn, aircraft_id: int, added: str, quarts: float, tach=None, oil_change=False, notes=None) -> tuple[int, float | None]:
    if tach is None:
        tach = db.current_hours(conn, aircraft_id)["tach"]
    cur = conn.execute("INSERT INTO oil_adds (aircraft_id, date, hours, quarts, oil_change, notes) VALUES (?,?,?,?,?,?)",
                       (aircraft_id, added, tach, quarts, 1 if oil_change else 0, notes))
    label = "Oil change saved." if oil_change else f"{quarts:g} qt saved."
    return db.record_undo(conn, label, [db.added("oil_adds", cur.lastrowid)]), tach


def add_squawk(conn, aircraft_id: int, title: str, detail=None, grounding=False, opened=None) -> tuple[int, int]:
    cur = conn.execute("INSERT INTO squawks (aircraft_id, opened, title, detail, grounding) VALUES (?,?,?,?,?)",
                       (aircraft_id, opened or date.today().isoformat(), title, detail, 1 if grounding else 0))
    return db.record_undo(conn, "Squawk saved.", [db.added("squawks", cur.lastrowid)]), cur.lastrowid


def close_squawk(conn, aircraft_id: int, squawk_id: int, closed: str, resolution=None) -> int | None:
    was = db.before(conn, "squawks", squawk_id)
    n = conn.execute("UPDATE squawks SET closed = ?, resolution = ? WHERE id = ? AND aircraft_id = ? AND closed IS NULL",
                     (closed, resolution, squawk_id, aircraft_id)).rowcount
    return db.record_undo(conn, "Squawk closed.", [was]) if n else None


def add_flight(conn, aircraft_id: int, fields: dict) -> int:
    db.upsert_flight(conn, aircraft_id, fields)
    fid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return db.record_undo(conn, "Flight saved.", [db.added("flights", fid)])


def delete_flight(conn, aircraft_id: int, flight_id: int) -> int | None:
    was = db.before(conn, "flights", flight_id)
    n = conn.execute("DELETE FROM flights WHERE id = ? AND aircraft_id = ?", (flight_id, aircraft_id)).rowcount
    return db.record_undo(conn, "Flight deleted.", [was]) if n else None
