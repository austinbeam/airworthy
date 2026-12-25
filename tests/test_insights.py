import sqlite3
from datetime import date, timedelta

from app import db, due, insights

TODAY = date(2026, 12, 1)


def item(**kw):
    return {"id": 1, "name": "Thing", "meter": "tach", "interval_hours": None, "interval_months": None, "interval_days": None,
            "reference": None, "required": None, "warn_hours": 10, **kw}


def view(status=due.OK, hours_left=None, days_left=None, **kw):
    d = due.Due(status, TODAY + timedelta(days=days_left) if days_left is not None else None,
                due_hours=1000 + hours_left if hours_left is not None else None, days_left=days_left, hours_left=hours_left)
    return insights.view(item(**kw), d, 10.0, TODAY)


def test_view_text():
    assert view(due.OVERDUE, hours_left=-2.5).text == "2.5 hours over"
    assert view(due.OVERDUE, days_left=-3).text == "Lapsed Nov 28"
    assert view(hours_left=20).text == "20 hours left, about January 2027"
    # Whichever limit arrives first is the one shown.
    assert view(hours_left=100, days_left=40).text == "40 days left"
    assert view(due.UNKNOWN).text == "Date needed"


def test_flight_check():
    ok = due.Due(due.OK, TODAY)
    none = due.Due(due.OVERDUE)
    late_ifr = view(due.OVERDUE, days_left=-1, required="ifr", name="Pitot-static")
    own_target = view(due.OVERDUE, hours_left=-1)
    assert insights.flight_check("vfr", [late_ifr, own_target], ok, [], TODAY).status == due.OK
    assert insights.flight_check("ifr", [late_ifr], ok, [], TODAY).status == due.OVERDUE
    assert insights.flight_check("ifr", [], none, [], TODAY).status == due.UNKNOWN
    assert insights.flight_check("vfr", [], none, [], TODAY).status == due.OK
    assert insights.flight_check("vfr", [], ok, [{"title": "Mag", "grounding": 1}], TODAY).text == "Mag"


def test_oil_trend_and_stops():
    p = lambda *r: [{"hrs_per_qt": x} for x in r]
    assert insights.oil_trend(p(7.1, 6.8, 6.2, 5.4)) == "up"
    assert insights.oil_trend(p(6, 6.2)) == "steady"
    assert insights.oil_trend(p(6)) is None
    assert insights.stops({"route": "KAAA -> KBBB -> TBD"}) == ["KAAA", "KBBB"]
    assert insights.stops({"route_from": "KAAA", "route_to": "1B1", "route": "x"}) == ["KAAA", "1B1"]


def test_migrates_older_database(tmp_path):
    path = tmp_path / "old.db"
    c = db.connect(str(path))
    db.create_aircraft(c, "N12345", None, None, None, None, None)
    c.execute("ALTER TABLE items DROP COLUMN required")
    c.commit()
    c.close()
    c = db.connect(str(path))
    assert c.execute("SELECT required FROM items WHERE name LIKE 'Annual%'").fetchone()[0] == "vfr"


def test_flight_circle_flights_are_not_doubled(tmp_path):
    c = db.connect(str(tmp_path / "t.db"))
    aid = db.create_aircraft(c, "N12345", None, None, None, None, None)
    db.upsert_flight(c, aid, dict(date="2026-11-10", source="flightcircle", source_key="fc:2026-11-12 10:00:00", total_time=3.0))
    flight = lambda d, k: dict(date=d, source="foreflight", source_key=k, total_time=1.0, aircraft_tail="N12345", tail="N12345")
    n = db.import_flights(c, [flight("2026-11-11", "a"), flight("2026-11-20", "b")])
    assert (n["covered"], n["added"]) == (1, 1)


def test_nav_database_becomes_a_schedule(tmp_path):
    path = str(tmp_path / "old.db")
    c = db.connect(path)
    db.create_aircraft(c, "N12345", None, None, None, None, None)
    db.save_item(c, dict(aircraft_id=1, name="Nav database update", interval_days=28, last_done_date="2026-10-23"))
    c.execute("ALTER TABLE items DROP COLUMN schedule")
    c.commit()
    c.close()
    c = db.connect(path)
    get = lambda: dict(c.execute("SELECT * FROM items WHERE name LIKE 'Nav%'").fetchone())
    it = get()
    assert (it["schedule"], it["interval_days"]) == ("nav", None)
    d = due.item_due(it, TODAY, {})
    v = insights.view(it, d, None, TODAY)
    assert (v.text, v.why) == ("Lapsed Oct 29", "Cycle 2610, expired Oct 29")
    db.sign_off_item(c, it["id"], "2026-12-20", None, next_due_date="2027-01-21")  # next cycle, loaded early
    assert due.item_due(get(), TODAY, {}).due_date == date(2027, 1, 21)
    db.sign_off_item(c, it["id"], "2026-12-20", None)
    assert due.item_due(get(), TODAY, {}).due_date == date(2026, 12, 24)
