from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from pathlib import Path

from . import due, insights

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()

FLIGHT_FIELDS = ["date", "route_from", "route_to", "route", "time_out", "time_in", "total_time",
                 "hobbs_start", "hobbs_end", "tach_start", "tach_end", "oil_added_qt",
                 "fuel_added_gal", "fuel_used_gal", "landings", "remarks", "pilot_id"]


def db_path() -> str:
    return os.environ.get("TRACKER_DB", "/data/tracker.db")


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL") if path != ":memory:" else None
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


_mine: ContextVar[sqlite3.Connection | None] = ContextVar("connection", default=None)
_shared = None
_ready: set[str] = set()


def _open() -> sqlite3.Connection:
    """A connection to a database that's already up to date."""
    path = db_path()
    if path not in _ready or not Path(path).exists():
        connect(path).close()
        _ready.add(path)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def scope():
    """One request, one connection. Pages load many images at once, and those can't share a connection."""
    if db_path() == ":memory:":  # every connection would be its own empty database
        yield
        return
    conn = _open()
    token = _mine.set(conn)
    try:
        yield
    finally:
        _mine.reset(token)
        conn.close()  # drops anything not committed


def current() -> sqlite3.Connection:
    global _shared
    if _mine.get() is not None:
        return _mine.get()
    if _shared is None:
        _shared = connect()
    return _shared


def _migrate(conn):
    """Bring a database made by an earlier version up to date."""
    # Startup jobs connect at the same moment. The lock makes the second one wait, then find nothing left to do.
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    if "required" not in {r["name"] for r in conn.execute("PRAGMA table_info(items)")}:
        conn.execute("ALTER TABLE items ADD COLUMN required TEXT")
        conn.execute("UPDATE items SET required = 'vfr' WHERE category = 'ad' OR reference LIKE '14 CFR 91.409%' "
                     "OR reference LIKE '14 CFR 91.207%' OR reference LIKE '14 CFR 91.413%' "
                     "OR reference LIKE '14 CFR 47.40%'")
        conn.execute("UPDATE items SET required = 'ifr' WHERE reference LIKE '14 CFR 91.411%'")
    if "schedule" not in {r["name"] for r in conn.execute("PRAGMA table_info(items)")}:
        conn.execute("ALTER TABLE items ADD COLUMN schedule TEXT")
        conn.execute("UPDATE items SET schedule = 'nav', interval_days = NULL, due_date_fixed = NULL "
                     "WHERE interval_days = 28 AND name LIKE '%database%'")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(aircraft)")}
    for col, kind in (("serial", "TEXT"), ("propeller", "TEXT"), ("ad_terms", "TEXT"),
                      ("overhaul_cost", "REAL"), ("overhaul_hours", "REAL")):
        if col not in have:
            conn.execute(f"ALTER TABLE aircraft ADD COLUMN {col} {kind}")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(flights)")}
    for col in ("imported", "gone"):
        if col not in have:
            conn.execute(f"ALTER TABLE flights ADD COLUMN {col} TEXT")
    if "pilot_id" not in have:
        conn.execute("ALTER TABLE flights ADD COLUMN pilot_id INTEGER REFERENCES pilots(id)")
        # Flight Circle imports used to put "Pilot; notes" in the remarks.
        for r in conn.execute("SELECT id, remarks FROM flights WHERE source = 'flightcircle' AND remarks IS NOT NULL").fetchall():
            name, _, notes = r["remarks"].partition("; ")
            if name != "Maintenance":
                conn.execute("UPDATE flights SET pilot_id = ?, remarks = ? WHERE id = ?", (pilot_id(conn, name), notes or None, r["id"]))
    have = {r["name"] for r in conn.execute("PRAGMA table_info(log_entries)")}
    for col, kind in (("title", "TEXT"), ("summary", "TEXT"), ("system", "TEXT"), ("hobbs", "REAL"), ("details", "TEXT")):
        if col not in have:
            conn.execute(f"ALTER TABLE log_entries ADD COLUMN {col} {kind}")
    conn.commit()


# Starting set of items for a US Part 91 single-engine piston. Every one can be
# edited or deactivated; intervals are the regulatory or common defaults.
DEFAULT_ITEMS = [
    dict(name="Annual inspection", category="inspection", reference="14 CFR 91.409(a)", required="vfr",
         interval_months=12, end_of_month=1, warn_days=45),
    dict(name="Oil change", category="inspection", reference="Engine maker recommendation",
         interval_hours=50, interval_months=4, warn_hours=5, warn_days=14),
    dict(name="ELT inspection", category="inspection", reference="14 CFR 91.207(d)", required="vfr",
         interval_months=12, end_of_month=1),
    dict(name="ELT battery", category="component", reference="14 CFR 91.207(c)", required="vfr",
         notes="Set the fixed due date from the battery label."),
    dict(name="Transponder check", category="inspection", reference="14 CFR 91.413", required="vfr",
         interval_months=24, end_of_month=1, warn_days=60),
    dict(name="Pitot-static / altimeter (IFR)", category="inspection", reference="14 CFR 91.411", required="ifr",
         interval_months=24, end_of_month=1, warn_days=60),
    dict(name="Registration renewal", category="admin", reference="14 CFR 47.40", required="vfr",
         interval_months=84, end_of_month=1, warn_days=120),
]


def create_aircraft(conn, tail, make_model=None, engine=None, home_base=None,
                    hobbs_base=None, tach_base=None, seed_items=True) -> int:
    cur = conn.execute(
        "INSERT INTO aircraft (tail, make_model, engine, home_base, hobbs_base, tach_base) VALUES (?,?,?,?,?,?)",
        (tail.upper(), make_model, engine, home_base, hobbs_base, tach_base))
    aid = cur.lastrowid
    if seed_items:
        for it in DEFAULT_ITEMS:
            save_item(conn, {"aircraft_id": aid, **it})
    conn.commit()
    return aid


def aircraft_by_tail(conn, tail: str):
    return conn.execute("SELECT * FROM aircraft WHERE tail = ?", (tail.upper(),)).fetchone()


def all_aircraft(conn):
    return conn.execute("SELECT * FROM aircraft ORDER BY tail").fetchall()


def current_hours(conn, aircraft_id: int) -> dict[str, float | None]:
    """Latest meter readings, from the most recent flight that has each one.

    Uses the latest flight, not the highest value, so a replaced meter (e.g. the
    Hobbs moving to the GI-275's aircraft time) takes over from its first flight.
    """
    ac = conn.execute("SELECT hobbs_base, tach_base FROM aircraft WHERE id = ?", (aircraft_id,)).fetchone()
    out = {}
    for meter in ("hobbs", "tach"):
        row = conn.execute(
            f"SELECT {meter}_end AS v FROM flights WHERE aircraft_id = ? AND {meter}_end IS NOT NULL "
            f"ORDER BY date DESC, {meter}_end DESC LIMIT 1", (aircraft_id,)).fetchone()
        out[meter] = row["v"] if row else ac[f"{meter}_base"]
    return out


def unmetered(conn, aircraft_id: int) -> dict | None:
    """Flights since the last tach reading. Hour-based items don't know about these yet."""
    r = conn.execute("SELECT COUNT(*) AS n, ROUND(SUM(total_time), 1) AS hours, MAX(date) AS last FROM flights WHERE aircraft_id = ? AND date > "
                     "IFNULL((SELECT MAX(date) FROM flights WHERE aircraft_id = ? AND tach_end IS NOT NULL), '')", (aircraft_id, aircraft_id)).fetchone()
    return dict(r) if r["n"] else None


# --- flights ---------------------------------------------------------------

def upsert_flight(conn, aircraft_id: int, f: dict) -> str:
    """Insert or update a flight. Returns 'added', 'updated' or 'unchanged'.

    Matches first on source_key, then on the same aircraft/date/route/total
    so a flight that arrives from both the CSV and the connector is stored once.
    From the connector, only what changed in ForeFlight since the last import is applied,
    including fields that were cleared, so readings entered here stay. From anywhere else,
    fields already set are only overwritten by non-empty values.
    """
    existing = None
    connector = str(f.get("source_key") or "").startswith("ff:")
    if f.get("source_key"):
        existing = conn.execute("SELECT * FROM flights WHERE source_key = ?", (f["source_key"],)).fetchone()
    if existing is None and f.get("source", "manual") != "manual":
        existing = conn.execute(
            "SELECT * FROM flights WHERE aircraft_id = ? AND date = ? AND IFNULL(route_from,'') = IFNULL(?,'') "
            "AND IFNULL(route_to,'') = IFNULL(?,'') AND ABS(IFNULL(total_time,0) - IFNULL(?,0)) < 0.05 "
            "AND NOT (? AND IFNULL(source_key,'') LIKE 'ff:%')",  # another ForeFlight entry is another flight
            (aircraft_id, f["date"], f.get("route_from"), f.get("route_to"), f.get("total_time"), connector)).fetchone()
    if existing is None:
        cols = ["aircraft_id", "source", "source_key", "imported"] + FLIGHT_FIELDS
        vals = [aircraft_id, f.get("source", "manual"), f.get("source_key"), _said(f) if connector else None] + [f.get(c) for c in FLIGHT_FIELDS]
        conn.execute(f"INSERT INTO flights ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        return "added"
    if existing["source_key"] and conn.execute("SELECT 1 FROM flights WHERE source_key LIKE ? || '#%'", (existing["source_key"],)).fetchone():
        return "unchanged"  # split into legs here
    changes = {c: f[c] for c in FLIGHT_FIELDS if f.get(c) not in (None, "") and f.get(c) != existing[c]}
    if existing["pilot_id"]:
        changes.pop("pilot_id", None)  # importing again doesn't undo a change made here
    if connector:
        last = json.loads(existing["imported"]) if existing["imported"] else None
        if last is not None:
            changes = {c: v for c, v in changes.items() if v != last.get(c)}
            changes |= {c: None for c in FLIGHT_FIELDS if f.get(c) in (None, "") and last.get(c) not in (None, "")
                        and existing[c] == last[c]}
        # From now on this is that entry's flight, so later edits to its date or route still find it.
        conn.execute("UPDATE flights SET source = ?, source_key = ?, imported = ?, aircraft_id = ?, gone = NULL WHERE id = ?",
                     (f["source"], f["source_key"], _said(f), aircraft_id, existing["id"]))
    if not changes:
        return "unchanged"
    sets = ", ".join(f"{c} = ?" for c in changes) + ", updated_at = datetime('now')"
    conn.execute(f"UPDATE flights SET {sets} WHERE id = ?", [*changes.values(), existing["id"]])
    return "updated"


def _said(f: dict) -> str:
    return json.dumps({c: f.get(c) for c in FLIGHT_FIELDS})


def _plausible(conn, aircraft_id: int, f: dict, field: str) -> bool:
    """Whether a reading found in free text fits between the flights around it ("Hobbs 1.4" may be a duration).

    The flight's own earlier reading doesn't count, so it can be corrected in either direction."""
    others = f"FROM flights WHERE aircraft_id = ? AND {field} IS NOT NULL AND IFNULL(source_key, '') != ?"
    key = (aircraft_id, f.get("source_key") or "")
    before = conn.execute(f"SELECT {field} AS v {others} AND date < ? ORDER BY date DESC, {field} DESC LIMIT 1", (*key, f["date"])).fetchone()
    after = conn.execute(f"SELECT {field} AS v {others} AND date > ? ORDER BY date, {field} LIMIT 1", (*key, f["date"])).fetchone()
    low = before["v"] if before else conn.execute(f"SELECT {field.removesuffix('_end')}_base AS v FROM aircraft WHERE id = ?",
                                                  (aircraft_id,)).fetchone()["v"]
    return (low is None or low <= f[field] <= low + 100) and (after is None or f[field] <= after["v"])


def flag_gone(conn, listed: dict[str, str], since: str) -> int:
    """Flag flights whose ForeFlight logbook entry is no longer there, or is now for another aircraft.

    listed is every entry dated since then: source_key -> tail. Nothing is removed, because deleting an entry
    from a pilot logbook doesn't mean the airplane didn't fly. The owner decides."""
    date.fromisoformat(since)
    n = 0
    for r in conn.execute("SELECT f.id, f.source_key, a.tail FROM flights f JOIN aircraft a ON a.id = f.aircraft_id "
                          "WHERE f.source_key LIKE 'ff:%' AND f.gone IS NULL AND f.date >= ?", (since,)).fetchall():
        if listed.get(r["source_key"], "").upper() != r["tail"].upper():
            conn.execute("UPDATE flights SET gone = 'ask' WHERE id = ?", (r["id"],))
            n += 1
    conn.commit()
    return n


def gone_flights(conn, aircraft_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM flights WHERE aircraft_id = ? AND gone = 'ask' ORDER BY date DESC", (aircraft_id,))]


def flight_circle_through(conn, aircraft_id: int) -> str | None:
    """Date of the last flight brought over from Flight Circle, which has every flight up to then."""
    r = conn.execute("SELECT MAX(source_key) AS k FROM flights WHERE aircraft_id = ? AND source = 'flightcircle'",
                     (aircraft_id,)).fetchone()
    return r["k"][3:13] if r["k"] else None


def import_flights(conn, flights: list[dict], create_missing: bool = False) -> dict:
    """Import parsed flights; skips flights for aircraft that aren't set up."""
    counts = {"added": 0, "updated": 0, "unchanged": 0, "skipped": 0, "covered": 0}
    skipped_tails = set()
    for f in flights:
        ac = aircraft_by_tail(conn, f["tail"]) if f.get("tail") else None
        if ac is None:
            if create_missing and f.get("tail"):
                ac = {"id": create_aircraft(conn, f["tail"])}
            else:
                counts["skipped"] += 1
                skipped_tails.add(f.get("tail") or "?")
                continue
        # A Flight Circle trip already holds these legs; adding them again would double the hours.
        through = flight_circle_through(conn, ac["id"])
        if through and f["date"] <= through:
            counts["covered"] += 1
            continue
        for field in f.get("read_from_remarks", ()):
            if not _plausible(conn, ac["id"], f, field):
                f = {**f, field: None}
        counts[upsert_flight(conn, ac["id"], f)] += 1
    fill_pilot(conn)
    conn.commit()
    counts["skipped_tails"] = sorted(skipped_tails)
    return counts


# --- pilots ----------------------------------------------------------------

def pilot_id(conn, name: str | None) -> int | None:
    """The pilot with this name, added if new. No name means the default pilot."""
    name = " ".join((name or "").split())
    if not name:
        r = conn.execute("SELECT id FROM pilots WHERE is_default").fetchone()
        return r["id"] if r else None
    conn.execute("INSERT OR IGNORE INTO pilots (name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM pilots WHERE name = ?", (name,)).fetchone()["id"]


def pilots(conn, aircraft_id: int) -> list[dict]:
    """The default pilot first, then by flights in this aircraft."""
    return [dict(r) for r in conn.execute(
        "SELECT p.id, p.name, p.is_default, COUNT(f.id) AS flights, ROUND(IFNULL(SUM(f.total_time), 0), 1) AS hours FROM pilots p "
        "LEFT JOIN flights f ON f.pilot_id = p.id AND f.aircraft_id = ? GROUP BY p.id "
        "ORDER BY p.is_default DESC, flights DESC, p.name", (aircraft_id,))]


def set_default_pilot(conn, name: str):
    """ForeFlight flights without a pilot get this one too, since the logbook is theirs."""
    pid = pilot_id(conn, name)
    if pid is None:
        raise ValueError("Enter a name.")
    conn.execute("UPDATE pilots SET is_default = (id = ?)", (pid,))
    fill_pilot(conn)
    conn.commit()


def fill_pilot(conn):
    conn.execute("UPDATE flights SET pilot_id = (SELECT id FROM pilots WHERE is_default) WHERE source LIKE 'foreflight%' AND pilot_id IS NULL")


def rename_pilot(conn, pid: int, name: str):
    """Correct a name. Taking a name already in the list combines the two."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("Enter a name.")
    other = conn.execute("SELECT id FROM pilots WHERE name = ? AND id != ?", (name, pid)).fetchone()
    if other:
        conn.execute("UPDATE flights SET pilot_id = ? WHERE pilot_id = ?", (other["id"], pid))
        conn.execute("UPDATE pilots SET is_default = 1 WHERE id = ? AND (SELECT is_default FROM pilots WHERE id = ?)", (other["id"], pid))
        conn.execute("DELETE FROM pilots WHERE id = ?", (pid,))
    else:
        conn.execute("UPDATE pilots SET name = ? WHERE id = ?", (name, pid))
    conn.commit()


def flights(conn, aircraft_id: int, limit: int = 200, pilot: int | None = None):
    """Newest first. pilot 0 is flights with no pilot recorded."""
    return conn.execute("SELECT f.*, p.name AS pilot FROM flights f LEFT JOIN pilots p ON p.id = f.pilot_id WHERE f.aircraft_id = ? "
                        "AND (? IS NULL OR IFNULL(f.pilot_id, 0) = ?) ORDER BY f.date DESC, f.time_out DESC, f.id DESC LIMIT ?",
                        (aircraft_id, pilot, pilot, limit)).fetchall()


# --- items -----------------------------------------------------------------

ITEM_FIELDS = ["name", "category", "reference", "required", "interval_months", "interval_days", "interval_hours", "schedule", "meter",
               "end_of_month", "warn_days", "warn_hours", "last_done_date", "last_done_hours",
               "due_date_fixed", "due_hours_fixed", "notes", "active"]


def save_item(conn, it: dict) -> int:
    vals = {k: it[k] for k in ITEM_FIELDS if k in it}
    if it.get("id"):
        sets = ", ".join(f"{k} = ?" for k in vals)
        conn.execute(f"UPDATE items SET {sets} WHERE id = ?", [*vals.values(), it["id"]])
        conn.commit()
        return it["id"]
    cols = ["aircraft_id", *vals]
    cur = conn.execute(f"INSERT INTO items ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       [it["aircraft_id"], *vals.values()])
    conn.commit()
    return cur.lastrowid


def sign_off_item(conn, item_id: int, done_date: str, done_hours: float | None, by_whom=None, notes=None,
                  next_due_date: str | None = None, next_due_hours: float | None = None):
    log = conn.execute("INSERT INTO item_log (item_id, done_date, done_hours, by_whom, notes) VALUES (?,?,?,?,?)",
                       (item_id, done_date, done_hours, by_whom, notes))
    # Interval items roll forward from this sign-off, so one-off due values
    # (for example carried over from Flight Circle) are cleared. Items with no
    # interval (ELT battery, tires, TBO) take the next due values given here, and
    # so do nav databases, where it's the day the loaded cycle expires.
    it = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    has_interval = bool(it["interval_months"] or it["interval_days"] or it["interval_hours"])
    conn.execute(
        "UPDATE items SET last_done_date = ?, last_done_hours = ?, due_date_fixed = ?, due_hours_fixed = ? WHERE id = ?",
        (done_date, done_hours, None if has_interval else next_due_date,
         None if has_interval else next_due_hours, item_id))
    conn.commit()
    return log.lastrowid


def items_with_due(conn, aircraft_id: int, today: date | None = None):
    today = today or date.today()
    hours = current_hours(conn, aircraft_id)
    rows = conn.execute("SELECT * FROM items WHERE aircraft_id = ? AND active = 1", (aircraft_id,)).fetchall()
    out = [(dict(r), due.item_due(dict(r), today, hours)) for r in rows]
    order = {due.OVERDUE: 0, due.DUE_SOON: 1, due.UNKNOWN: 2, due.OK: 3}
    out.sort(key=lambda x: (order[x[1].status], x[1].days_left if x[1].days_left is not None else 10**6,
                            x[1].hours_left if x[1].hours_left is not None else 10**6))
    return out


# --- VOR, squawks, oil -----------------------------------------------------

def last_vor(conn, aircraft_id: int):
    """The latest check that passed. A failed check doesn't renew the 30 days."""
    for r in conn.execute("SELECT * FROM vor_checks WHERE aircraft_id = ? ORDER BY date DESC, id DESC", (aircraft_id,)):
        if due.vor_within_limits(r["method"], r["bearing_error"], r["bearing_error_2"]) is not False:
            return r
    return None


def oil_events(conn, aircraft_id: int) -> list[dict]:
    ev = [dict(date=r["date"], hours=r["hours"], quarts=r["quarts"], oil_change=bool(r["oil_change"]))
          for r in conn.execute("SELECT * FROM oil_adds WHERE aircraft_id = ?", (aircraft_id,))]
    ev += [dict(date=r["date"], hours=r["tach_end"], quarts=r["oil_added_qt"], oil_change=False)
           for r in conn.execute("SELECT * FROM flights WHERE aircraft_id = ? AND oil_added_qt > 0", (aircraft_id,))]
    # Item sign-offs for the oil change count as a reset point.
    ev += [dict(date=r["done_date"], hours=r["done_hours"], quarts=0, oil_change=True)
           for r in conn.execute("SELECT l.* FROM item_log l JOIN items i ON i.id = l.item_id "
                                 "WHERE i.aircraft_id = ? AND i.name LIKE 'Oil change%'", (aircraft_id,))]
    return ev


def _tach_on(conn, aircraft_id: int, day: str) -> float | None:
    r = conn.execute("SELECT tach_end FROM flights WHERE aircraft_id = ? AND date <= ? AND tach_end IS NOT NULL "
                     "ORDER BY date DESC, tach_end DESC LIMIT 1", (aircraft_id, day)).fetchone()
    return r["tach_end"] if r else None


def oil_summary(conn, aircraft_id: int, today: date) -> dict:
    events = oil_events(conn, aircraft_id)
    annuals = conn.execute(
        "SELECT last_done_date AS d FROM items WHERE aircraft_id = ? AND name LIKE 'Annual%' AND last_done_date IS NOT NULL "
        "UNION SELECT l.done_date FROM item_log l JOIN items i ON i.id = l.item_id "
        "WHERE i.aircraft_id = ? AND i.name LIKE 'Annual%'", (aircraft_id, aircraft_id)).fetchall()
    breaks = [(r["d"], _tach_on(conn, aircraft_id, r["d"])) for r in annuals]
    periods = insights.oil_periods(events, [b for b in breaks if b[1] is not None], today)
    trend = insights.oil_trend(periods)
    out = due.oil_trend(due.oil_intervals(events))
    out.update(periods=periods, trend=trend, rising=trend == "up")
    return out


def clocks(conn, aircraft_id: int) -> dict[str, dict]:
    """Total time now for each component that has one set."""
    now = current_hours(conn, aircraft_id)
    out = {}
    for r in conn.execute("SELECT * FROM clocks WHERE aircraft_id = ?", (aircraft_id,)):
        reading = now[r["meter"]]
        # A reading below the starting point means the meter was replaced or reset.
        good = reading is not None and reading >= r["meter_reading"] - 0.05
        out[r["component"]] = {**dict(r), "now": round(r["total"] + reading - r["meter_reading"], 1) if good else r["total"],
                               "stale": not good}
    return out


def set_clock(conn, aircraft_id: int, component: str, total: float, meter: str, reading: float, basis=None) -> int:
    conn.execute("INSERT INTO clocks (aircraft_id, component, total, meter, meter_reading, basis) VALUES (?,?,?,?,?,?) "
                 "ON CONFLICT (aircraft_id, component) DO UPDATE SET total = excluded.total, meter = excluded.meter, "
                 "meter_reading = excluded.meter_reading, basis = excluded.basis",
                 (aircraft_id, component, total, meter, reading, basis))
    return conn.execute("SELECT id FROM clocks WHERE aircraft_id = ? AND component = ?", (aircraft_id, component)).fetchone()["id"]


def status_summary(conn, aircraft_id: int, today: date | None = None) -> dict:
    """Everything the dashboard, API and notifier need about one aircraft."""
    today = today or date.today()
    items = items_with_due(conn, aircraft_id, today)
    v = last_vor(conn, aircraft_id)
    vor = due.vor_status(date.fromisoformat(v["date"]) if v else None, today)
    open_sq = conn.execute("SELECT * FROM squawks WHERE aircraft_id = ? AND closed IS NULL ORDER BY opened DESC",
                           (aircraft_id,)).fetchall()
    worst = due.OK
    for _, d in items:
        worst = due.worst(worst, d.status if d.status != due.UNKNOWN else due.OK)
    if any(s["grounding"] for s in open_sq):
        worst = due.OVERDUE
    monthly = insights.pace([dict(f) for f in flights(conn, aircraft_id, 2000)], today)
    views = insights.order([insights.view(it, d, monthly, today) for it, d in items])
    return {
        "pace": monthly,
        "views": views,
        "vfr": insights.flight_check("vfr", views, vor, open_sq, today),
        "ifr": insights.flight_check("ifr", views, vor, open_sq, today),
        "hours": current_hours(conn, aircraft_id),
        "unmetered": unmetered(conn, aircraft_id),
        "clocks": clocks(conn, aircraft_id),
        "due_items": items,
        "vor": vor,
        "last_vor": v,
        "oil": oil_summary(conn, aircraft_id, today),
        "squawks": open_sq,
        "worst": worst,
    }


def get_setting(conn, key, default=None):
    r = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))
    conn.commit()


# --- undo ------------------------------------------------------------------

UNDO_TABLES = ("items", "item_log", "vor_checks", "squawks", "oil_adds", "flights", "files", "log_entries",
               "links", "expenses", "clocks", "aircraft", "ad_notices", "burns")
UNDO_KEEP = 50


def before(conn, table: str, row_id: int) -> dict:
    """An undo step that puts this row back as it is now."""
    r = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    return {"table": table, "id": row_id, "row": dict(r) if r else None}


def added(table: str, row_id: int) -> dict:
    """An undo step that removes a newly added row."""
    return {"table": table, "id": row_id, "row": None}


def record_undo(conn, label: str, ops: list[dict]) -> int:
    cur = conn.execute("INSERT INTO undo (label, ops) VALUES (?, ?)", (label, json.dumps(ops)))
    conn.execute("DELETE FROM undo WHERE id <= ?", (cur.lastrowid - UNDO_KEEP,))
    conn.commit()
    return cur.lastrowid


def undo(conn, undo_id: int) -> bool:
    """Reverse one change. Only the newest change can be undone, so a later one is never clobbered."""
    r = conn.execute("SELECT * FROM undo ORDER BY id DESC LIMIT 1").fetchone()
    if r is None or r["id"] != undo_id:
        return False
    for op in reversed(json.loads(r["ops"])):
        table, row = op["table"], op["row"]
        if table not in UNDO_TABLES:
            raise ValueError(f"can't undo {table}")
        if row is None:
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (op["id"],))
        elif conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (op["id"],)).fetchone():
            sets = ", ".join(f"{k} = ?" for k in row)
            conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*row.values(), op["id"]])
        else:
            conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", [*row.values()])
    conn.execute("DELETE FROM undo WHERE id = ?", (undo_id,))
    conn.commit()
    return True
