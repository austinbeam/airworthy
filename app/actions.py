"""Every change someone can make, from the pages or from Claude. Each one can be undone."""
from __future__ import annotations

from datetime import date

from . import advisories, breakdown, db, due, insights, library, logbook


def _when(d: date) -> str:
    return insights.day(d, date.today())


def sign_off(conn, item_id: int, done_date: str, done_hours=None, by_whom=None, notes=None,
             next_due_date=None, next_due_hours=None, photos=()) -> int:
    was = db.before(conn, "items", item_id)
    if photos:  # first, so an unreadable photo stops the sign-off instead of half-saving it
        book = logbook.book_for(was["row"]["name"])
        fid, more = _attach(conn, was["row"]["aircraft_id"], photos, f"{was['row']['name']}, {done_date}", "logbook", book)
    log_id = db.sign_off_item(conn, item_id, done_date, done_hours, by_whom, notes, next_due_date, next_due_hours)
    it = dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())
    d = due.item_due(it, date.today(), db.current_hours(conn, it["aircraft_id"]))
    parts = ([_when(d.due_date)] if d.due_date else []) + ([f"{d.due_hours:.1f} {it['meter']}"] if d.due_hours is not None else [])
    label = f"{it['name']} saved." + (f" Next {' or '.join(parts)}." if parts else "")
    ops = [was, db.added("item_log", log_id)]
    if photos:
        # A photo of the logbook page becomes a logbook entry, tied to this item.
        text = f"{it['name']}. {notes}" if notes else f"{it['name']}. See the page."
        eid = logbook.save_entry(conn, it["aircraft_id"], dict(book=book, date=done_date, text=text, signed_by=by_whom, file_id=fid,
                                                               page=1, tach=done_hours if it["meter"] == "tach" else None))
        lid = logbook.link(conn, "entry", eid, "item", item_id)
        ops += [*more, db.added("log_entries", eid), db.added("links", lid)]
    return db.record_undo(conn, label, ops)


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


def _attach(conn, aircraft_id: int, photos, title: str, kind: str = "photo", book=None, target=None, target_id=None):
    """Store photos and tie them to something. Returns (file id, undo steps)."""
    fid, new = library.add(conn, aircraft_id, list(photos), title, kind, book)
    ops = [db.added("files", fid)] if new else []
    if target:
        lid = logbook.link(conn, "file", fid, target, target_id)
        ops += [db.added("links", lid)] if lid else []
    return fid, ops


def add_squawk(conn, aircraft_id: int, title: str, detail=None, grounding=False, opened=None, photos=()) -> tuple[int, int]:
    cur = conn.execute("INSERT INTO squawks (aircraft_id, opened, title, detail, grounding) VALUES (?,?,?,?,?)",
                       (aircraft_id, opened or date.today().isoformat(), title, detail, 1 if grounding else 0))
    ops = [db.added("squawks", cur.lastrowid)]
    if photos:
        ops += _attach(conn, aircraft_id, photos, title, target="squawk", target_id=cur.lastrowid)[1]
    return db.record_undo(conn, "Squawk saved.", ops), cur.lastrowid


def close_squawk(conn, aircraft_id: int, squawk_id: int, closed: str, resolution=None) -> int | None:
    was = db.before(conn, "squawks", squawk_id)
    n = conn.execute("UPDATE squawks SET closed = ?, resolution = ? WHERE id = ? AND aircraft_id = ? AND closed IS NULL",
                     (closed, resolution, squawk_id, aircraft_id)).rowcount
    return db.record_undo(conn, "Squawk closed.", [was]) if n else None


def add_flight(conn, aircraft_id: int, fields: dict) -> int:
    """Add a flown flight by hand. Its readings have to fit the flights around it."""
    day = fields["date"]
    if day > date.today().isoformat():
        raise ValueError("That date is in the future. The flight log is for flights already flown.")
    through = db.flight_circle_through(conn, aircraft_id)
    if through and day < through:
        raise ValueError(f"Flight Circle already covers flights through {through}, so this would count the hours twice.")
    for m, label in (("tach", "tach"), ("hobbs", "Hobbs")):
        out, in_ = fields.get(f"{m}_start"), fields.get(f"{m}_end")
        if out is not None and in_ is not None and in_ < out:
            raise ValueError(f"The {label} in ({in_:g}) is lower than the {label} out ({out:g}).")
    tach = fields.get("tach_end")  # not the Hobbs, which can be swapped for one that reads lower
    for when, order, wrong in (("<", "DESC", lambda v: tach < v), (">", "ASC", lambda v: tach > v)):
        near = conn.execute(f"SELECT tach_end AS v FROM flights WHERE aircraft_id = ? AND date {when} ? AND tach_end IS NOT NULL "
                            f"ORDER BY date {order}, tach_end {order} LIMIT 1", (aircraft_id, day)).fetchone()
        if tach is not None and near and wrong(near["v"]):
            raise ValueError(f"The tach read {near['v']:.1f} on {'an earlier' if when == '<' else 'a later'} flight, so it can't be {tach:g} on this one.")
    if fields.get("total_time") is None and None not in (fields.get("hobbs_start"), fields.get("hobbs_end")):
        fields = {**fields, "total_time": round(fields["hobbs_end"] - fields["hobbs_start"], 1)}
    fields = {**fields, "pilot_id": db.pilot_id(conn, fields.get("pilot"))}
    db.upsert_flight(conn, aircraft_id, fields)
    fid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return db.record_undo(conn, "Flight saved.", [db.added("flights", fid)])


def split_flight(conn, aircraft_id: int, flight_id: int, hobbs: float, tach=None, first: dict | None = None, second: dict | None = None) -> tuple[int, int]:
    """Split one entry that covers several legs at a Hobbs reading. The hours stay the same in total.

    first and second can set date, pilot, route_from, route_to and remarks on each part. Returns (undo id, second part's id)."""
    f = conn.execute("SELECT * FROM flights WHERE id = ? AND aircraft_id = ?", (flight_id, aircraft_id)).fetchone()
    if f is None:
        raise ValueError("No such flight.")
    if f["source"].startswith("foreflight"):
        raise ValueError("That flight comes from ForeFlight, so split it there.")
    if f["hobbs_start"] is None or f["hobbs_end"] is None or not f["hobbs_start"] < hobbs < f["hobbs_end"]:
        raise ValueError("The Hobbs reading has to be between the flight's own Hobbs out and in.")
    if tach is not None and not (f["tach_start"] or 0) <= tach <= (f["tach_end"] or tach):
        raise ValueError("The tach reading has to be between the flight's own tach out and in.")
    was = db.before(conn, "flights", flight_id)
    parts = []
    for given, readings in ((first, dict(hobbs_end=hobbs, tach_end=tach, total_time=round(hobbs - f["hobbs_start"], 1))),
                            (second, dict(hobbs_start=hobbs, tach_start=tach, total_time=round(f["hobbs_end"] - hobbs, 1),
                                          oil_added_qt=None, fuel_added_gal=None, fuel_used_gal=None, landings=None, time_out=None))):
        given = {k: v for k, v in (given or {}).items() if v is not None}
        if "pilot" in given:
            given["pilot_id"] = db.pilot_id(conn, given.pop("pilot"))
        if "route_from" in given or "route_to" in given:
            given.setdefault("route", None)
        parts.append({**{c: f[c] for c in db.FLIGHT_FIELDS}, **readings, **given})
    conn.execute(f"UPDATE flights SET {', '.join(c + ' = ?' for c in parts[0])} WHERE id = ?", [*parts[0].values(), flight_id])
    key = None
    if f["source_key"]:  # so importing the same file again leaves the split alone
        base = f["source_key"].split("#")[0]
        n = conn.execute("SELECT COUNT(*) FROM flights WHERE source_key = ? OR source_key LIKE ? || '#%'", (base, base)).fetchone()[0]
        key = f"{base}#{n + 1}"
    row = {"aircraft_id": aircraft_id, "source": f["source"], "source_key": key, **parts[1]}
    new = conn.execute(f"INSERT INTO flights ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values())).lastrowid
    return db.record_undo(conn, "Flight split.", [was, db.added("flights", new)]), new


def set_pilot(conn, aircraft_id: int, flight_id: int, pilot: str) -> int | None:
    if not conn.execute("SELECT 1 FROM flights WHERE id = ? AND aircraft_id = ?", (flight_id, aircraft_id)).fetchone():
        return None
    was = db.before(conn, "flights", flight_id)
    conn.execute("UPDATE flights SET pilot_id = ? WHERE id = ?", (db.pilot_id(conn, pilot), flight_id))
    return db.record_undo(conn, "Pilot changed.", [was])


def log_meters(conn, aircraft_id: int, day: str, tach=None, hobbs=None) -> tuple[int, dict]:
    """Record a meter reading on the last flight up to that day, or as the starting point if there are none."""
    if tach is None and hobbs is None:
        raise ValueError("Enter a tach or Hobbs reading.")
    was = conn.execute("SELECT MAX(tach_end) AS t FROM flights WHERE aircraft_id = ? AND date = (SELECT MAX(date) FROM flights "
                       "WHERE aircraft_id = ? AND date < ? AND tach_end IS NOT NULL)", (aircraft_id, aircraft_id, day)).fetchone()["t"]
    if tach is not None and was is not None and tach < was:
        raise ValueError(f"The tach read {was:.1f} on an earlier flight, so it can't be {tach:g} now.")
    f = conn.execute("SELECT * FROM flights WHERE aircraft_id = ? AND date <= ? "
                     "ORDER BY date DESC, IFNULL(tach_end, 0) DESC, IFNULL(time_out, '') DESC, id DESC LIMIT 1", (aircraft_id, day)).fetchone()
    table, row_id, end = ("flights", f["id"], "end") if f else ("aircraft", aircraft_id, "base")
    before = db.before(conn, table, row_id)
    values = {f"{m}_{end}": v for m, v in (("tach", tach), ("hobbs", hobbs)) if v is not None}
    conn.execute(f"UPDATE {table} SET {', '.join(k + ' = ?' for k in values)} WHERE id = ?", [*values.values(), row_id])
    label = " and ".join(f"{m} {v:,.1f}" for m, v in (("Tach", tach), ("Hobbs", hobbs)) if v is not None)
    return db.record_undo(conn, f"{label} saved.", [before]), {"on_flight_dated": f["date"] if f else None}


def delete_flight(conn, aircraft_id: int, flight_id: int) -> int | None:
    """Remove a flight entered here, or one the owner says goes with its deleted ForeFlight entry."""
    if not conn.execute("SELECT 1 FROM flights WHERE id = ? AND aircraft_id = ? AND (source = 'manual' OR gone IS NOT NULL)",
                        (flight_id, aircraft_id)).fetchone():
        return None
    fuel = conn.execute("SELECT id FROM burns WHERE flight_id = ?", (flight_id,)).fetchall()
    # Undo runs these last to first, so the flight is back before its fuel record points to it.
    ops = [db.before(conn, "burns", b["id"]) for b in fuel] + [db.before(conn, "flights", flight_id)]
    conn.execute("UPDATE burns SET flight_id = NULL WHERE flight_id = ?", (flight_id,))
    conn.execute("DELETE FROM flights WHERE id = ?", (flight_id,))
    return db.record_undo(conn, "Flight removed.", ops)


def keep_flight(conn, aircraft_id: int, flight_id: int) -> int | None:
    """The airplane flew it, whatever the pilot logbook says now."""
    was = db.before(conn, "flights", flight_id)
    n = conn.execute("UPDATE flights SET gone = 'kept' WHERE id = ? AND aircraft_id = ? AND gone = 'ask'", (flight_id, aircraft_id)).rowcount
    return db.record_undo(conn, "Flight kept.", [was]) if n else None


# --- logbook ---------------------------------------------------------------

def add_file(conn, aircraft_id: int, streams, title: str, kind: str, book: str | None) -> tuple[int | None, int]:
    fid, new = library.add(conn, aircraft_id, streams, title, kind, book)
    return (db.record_undo(conn, f"{title} saved.", [db.added("files", fid)]) if new else None), fid


def edit_file(conn, file_id: int, title: str, kind: str, book: str | None) -> int:
    was = db.before(conn, "files", file_id)
    kind = kind if kind in library.KINDS else "document"
    conn.execute("UPDATE files SET title = ?, kind = ?, book = ? WHERE id = ?",
                 (title, kind, book if kind == "logbook" and book in library.BOOKS else None, file_id))
    return db.record_undo(conn, "Saved.", [was])


def _links_of(conn, source: str, source_id: int) -> list[dict]:
    return [db.before(conn, "links", r["id"]) for r in
            conn.execute("SELECT id FROM links WHERE source = ? AND source_id = ?", (source, source_id)).fetchall()]


def delete_file(conn, file_id: int) -> int:
    """Take a file off the list. Its bytes stay on disk, so Undo and older backups still work."""
    if conn.execute("SELECT 1 FROM log_entries WHERE file_id = ?", (file_id,)).fetchone():
        raise ValueError("Logbook entries point at this file. Delete or move those entries first.")
    ops = _links_of(conn, "file", file_id) + [db.before(conn, "files", file_id)]
    conn.execute("DELETE FROM links WHERE source = 'file' AND source_id = ?", (file_id,))
    conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
    return db.record_undo(conn, "File removed.", ops)


def save_entry(conn, aircraft_id: int, fields: dict, entry_id=None, items=None, squawks=None) -> tuple[int, int]:
    """Save a logbook entry. items=None links whatever the wording suggests."""
    was = ([db.before(conn, "log_entries", entry_id)] + _links_of(conn, "entry", entry_id)) if entry_id else []
    eid = logbook.save_entry(conn, aircraft_id, fields, entry_id)
    if items is None:
        rows = conn.execute("SELECT * FROM items WHERE aircraft_id = ? AND active = 1", (aircraft_id,)).fetchall()
        items = logbook.suggest(rows, fields["text"])
    logbook.set_links(conn, eid, "item", items)
    if squawks is not None:
        logbook.set_links(conn, eid, "squawk", squawks)
    new = [db.added("links", r["id"]) for r in conn.execute("SELECT id FROM links WHERE source = 'entry' AND source_id = ?", (eid,))]
    ops = was + ([] if entry_id else [db.added("log_entries", eid)]) + new
    return db.record_undo(conn, "Logbook entry saved.", ops), eid


def break_down(conn, entry_id: int, fields: dict) -> int:
    was = db.before(conn, "log_entries", entry_id)
    logbook.set_breakdown(conn, entry_id, breakdown.clean(fields))
    return db.record_undo(conn, "Entry breakdown saved.", [was])


def delete_entry(conn, entry_id: int) -> int:
    ops = _links_of(conn, "entry", entry_id) + [db.before(conn, "log_entries", entry_id)]
    conn.execute("DELETE FROM links WHERE source = 'entry' AND source_id = ?", (entry_id,))
    conn.execute("DELETE FROM log_entries WHERE id = ?", (entry_id,))
    return db.record_undo(conn, "Entry deleted.", ops)


# --- costs, details, ADs ---------------------------------------------------

def add_expense(conn, aircraft_id: int, day: str, category: str, amount: float, vendor=None, notes=None, monthly=False, photos=()) -> int:
    if amount is None:
        raise ValueError("Enter an amount.")
    cur = conn.execute("INSERT INTO expenses (aircraft_id, date, category, amount, vendor, notes, monthly) VALUES (?,?,?,?,?,?,?)",
                       (aircraft_id, day, category, amount, vendor, notes, int(monthly)))
    ops = [db.added("expenses", cur.lastrowid)]
    if photos:
        ops += _attach(conn, aircraft_id, photos, f"{vendor or category}, {day}", "document", target="expense", target_id=cur.lastrowid)[1]
    return db.record_undo(conn, f"${amount:,.2f} saved.", ops)


def change_expense(conn, aircraft_id: int, expense_id: int, what: str) -> int | None:
    was = db.before(conn, "expenses", expense_id)
    if not was["row"] or was["row"]["aircraft_id"] != aircraft_id or what not in ("delete", "end"):
        return None
    if what == "delete":
        conn.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
        return db.record_undo(conn, "Cost deleted.", [was])
    conn.execute("UPDATE expenses SET ended = ? WHERE id = ?", (date.today().isoformat(), expense_id))
    return db.record_undo(conn, "Monthly cost ended.", [was])


def save_details(conn, aircraft_id: int, fields: dict) -> int:
    was = db.before(conn, "aircraft", aircraft_id)
    conn.execute(f"UPDATE aircraft SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?", [*fields.values(), aircraft_id])
    return db.record_undo(conn, "Details saved.", [was])


def set_clock(conn, aircraft_id: int, component: str, total: float, meter: str, reading: float, basis=None) -> int:
    old = conn.execute("SELECT id FROM clocks WHERE aircraft_id = ? AND component = ?", (aircraft_id, component)).fetchone()
    was = db.before(conn, "clocks", old["id"]) if old else None
    cid = db.set_clock(conn, aircraft_id, component, total, meter, reading, basis)
    return db.record_undo(conn, f"{component.capitalize()} time saved.", [was or db.added("clocks", cid)])


def answer_ad(conn, aircraft_id: int, notice_id: int, status: str, note=None) -> tuple[int | None, int | None]:
    """Record whether an AD applies. One that does, and isn't tracked yet, becomes an item with no date."""
    n = next((x for x in advisories.notices(conn, aircraft_id) if x["id"] == notice_id), None)
    if n is None:
        return None, None
    ops, item_id = [db.before(conn, "ad_notices", notice_id)], None
    conn.execute("UPDATE ad_notices SET status = ?, note = COALESCE(?, note) WHERE id = ?", (status, note, notice_id))
    if status == "applies" and not n["item"] and not n["proposed"]:
        name = f"AD {n['ad_number']}" if n["ad_number"] else n["title"][:80]
        item_id = db.save_item(conn, {"aircraft_id": aircraft_id, "name": name, "category": "ad", "required": "vfr",
                                      "reference": f"AD {n['ad_number']}" if n["ad_number"] else n["document"], "notes": n["url"]})
        ops.append(db.added("items", item_id))
    return db.record_undo(conn, "AD saved." if not item_id else "AD added to Upkeep. Fill in when it was done.", ops), item_id
