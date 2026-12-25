import os
import tempfile
from datetime import date, datetime, timedelta, timezone

import pytest

os.environ.setdefault("TRACKER_DB", os.path.join(tempfile.mkdtemp(), "tracker.db"))
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["HOUSEKEEPING_DISABLED"] = "1"
os.environ["API_TOKEN"] = "t"

from fastapi.testclient import TestClient  # noqa: E402

from app import actions, db, foreflight, main, mcp_server, plans  # noqa: E402

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def plan(pid="p1", dep="2026-12-05T20:00:00.000Z", tail="N12345", frm="KAAA", to="BBB", local="2026-12-05"):
    return {"flight_plan_id": pid, "from": frm, "to": to, "route": "ABC, V16", "flight_rules": "IFR", "cruise_altitude_ft": 8000,
            "departure_time": {"instant_utc": dep, "local_date": local, "local_time_24": "14:00"}, "flight_time_seconds": 5400,
            "aircraft": {"aircraft_tail_number": tail}, "fuel": {"total_with_taxi": {"value": 24.06, "unit": "GALLONS"}}}


def entry(eid, day, frm="AAA", to="KBBB", hours=1.6, **kw):
    return {"logbook_entry_id": eid, "date": day, "route": {"from": frm, "to": to}, "aircraft": {"tail_number": "N12345"},
            "total_hours": hours, "status": "approved", **kw}


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.create_aircraft(c, "N12345", hobbs_base=800.0, tach_base=1500.0)
    return c


def save(c, *ps, **kw):
    return plans.save(c, [plans.from_connector(p) for p in ps], **kw)


def test_plans_update_and_disappear(conn):
    assert save(conn, plan(), plan("p2", "2026-12-08T15:00:00Z"))["added"] == 2
    assert save(conn, plan(dep="2026-12-05T21:00:00Z"), complete_from="2026-12-01T00:00:00Z") == {"added": 0, "updated": 1, "removed": 1}
    p, = plans.upcoming(conn, db.all_aircraft(conn)[0], NOW)
    assert p["departs"].startswith("2026-12-05T21:00") and p["check"].status != "ok"
    assert p["burnplan"].endswith("#import?from=KAAA&to=BBB&ete=1%3A30&fuel=24.1&tail=N12345")


def test_feed(conn):
    save(conn, plan(), plan("other", tail="N99999"), plan("old", "2026-11-01T20:00:00Z", local="2026-11-01"))
    it = conn.execute("SELECT id FROM items WHERE name LIKE 'Annual%'").fetchone()["id"]
    db.sign_off_item(conn, it, "2026-02-10", None)
    text = plans.feed(conn, NOW)
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    flat = text.replace("\r\n ", "")
    assert "SUMMARY:KAAA to BBB\\, N12345" in flat and "DTSTART:20261205T200000Z" in flat and "DTEND:20261205T213000Z" in flat
    assert "Route: ABC\\, V16" in flat and "N99999" not in flat and "plan-old" not in flat
    assert "DTSTART;VALUE=DATE:20270228" in flat and "Due: Annual inspection" in flat
    db.import_flights(conn, foreflight.approved([entry("e", "2026-12-05")]))
    assert "SUMMARY:Flown: KAAA to BBB" in plans.feed(conn, NOW + timedelta(days=30)).replace("\r\n ", "")
    db.set_setting(conn, "calendar_flights", "all")
    db.set_setting(conn, "calendar_due", "off")
    flat = plans.feed(conn, NOW)
    assert "N99999" in flat and "Due:" not in flat


def test_readings_from_remarks():
    r = foreflight.from_remarks
    assert r("Fun day. Tach 1,503.2 Hobbs: 2003.7, oil 1 qt") == {"tach_end": 1503.2, "hobbs_end": 2003.7, "oil_added_qt": 1.0}
    assert r("Added .5 quarts of oil") == {"oil_added_qt": 0.5}
    assert r("tach 2500 rpm in cruise, oil change at 1503") == {}


def test_unmetered_flights_ask_for_the_tach(conn):
    db.import_flights(conn, foreflight.approved([
        entry("b", "2026-12-06", "BBB", "AAA"), entry("a", "2026-12-05", remarks="Tach 1501.4, Hobbs 1.6"),
        entry("d", "2026-12-07", status="draft")]))
    assert db.current_hours(conn, 1) == {"hobbs": 800.0, "tach": 1501.4}  # "Hobbs 1.6" is a duration, not a reading
    assert db.unmetered(conn, 1) == {"n": 1, "hours": 1.6, "last": "2026-12-06"}
    with pytest.raises(ValueError):
        actions.log_meters(conn, 1, "2026-12-06", tach=1400)
    undo_id, _ = actions.log_meters(conn, 1, "2026-12-06", tach=1503.0)
    assert db.unmetered(conn, 1) is None and db.current_hours(conn, 1)["tach"] == 1503.0
    assert db.undo(conn, undo_id) and db.current_hours(conn, 1)["tach"] == 1501.4


def test_burns_wait_for_the_logbook(conn):
    b = plans.parse_burn("x1~n12345~2026-12-05~KAAA~BBB~24.4~100")
    assert plans.save_burns(conn, [b, {**b, "key": "x2", "tail": "N99999"}]) == {"saved": 1, "skipped": 1}
    assert conn.execute("SELECT flight_id FROM burns").fetchone()[0] is None
    db.import_flights(conn, foreflight.approved([entry("a", "2026-12-05"), entry("b", "2026-12-06")]))
    plans.match_burns(conn)
    used = lambda: [r[0] for r in conn.execute("SELECT fuel_used_gal FROM flights ORDER BY date")]
    assert used() == [24.4, None]
    plans.save_burns(conn, [{**b, "gallons": 25.0}])  # corrected in burnplan and sent again
    assert used() == [25.0, None]
    for bad in ("x~N1~2026-12-05~A~B~-4~10", "x~N1", "x~N1~soon~A~B~4~10"):
        with pytest.raises(ValueError):
            plans.parse_burn(bad)


def test_pages_and_public_access():
    with TestClient(main.app) as c:
        c.post("/aircraft", data={"tail": "N13579", "tach": "100"})
        base = "/a/N13579"
        assert "Google" in c.get(f"{base}/calendar").text
        secret = db.get_setting(main.conn(), "calendar_secret")
        public = {"cf-connecting-ip": "203.0.113.9"}
        r = c.get(f"/calendar/{secret}.ics", headers=public)
        assert r.status_code == 200 and r.text.startswith("BEGIN:VCALENDAR")
        assert c.get("/calendar/wrong.ics", headers=public).status_code == 404
        assert c.get("/burnplan", headers=public).status_code == 404
        c.post(f"{base}/calendar", data={"flights": "all", "due": "off", "new_address": "1"})
        assert c.get(f"/calendar/{secret}.ics").status_code == 404

        dep = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        day = (date.today() + timedelta(days=2)).isoformat()
        auth = {"Authorization": "Bearer t"}
        r = c.post("/api/foreflight/planned", headers=auth, json={"flights": [plan("web", dep, "N13579", local=day)]})
        assert r.json()["added"] == 1 and "Next flight" in c.get(base).text
        assert c.post("/api/foreflight/planned", json={}).status_code == 401
        assert "from burnplan" in c.get("/burnplan").text
        r = c.post("/burnplan", data={"f": [f"k~N13579~{day}~KAAA~BBB~20.5~90"]})
        assert "waiting for a logbook entry" in r.text
        assert c.post("/burnplan", data={"f": ["k~N00000~2026-12-01~A~B~20~90"]}).status_code == 400
        assert c.post("/burnplan", data={"f": ["x"]}, headers={"sec-fetch-site": "cross-site"}).status_code == 403


def test_sync_steps():
    with db.scope():
        steps = mcp_server.start_foreflight_sync()
        assert "import_foreflight_entries" in " ".join(steps["steps"])
        mcp_server.import_foreflight_entries([])
        assert mcp_server.start_foreflight_sync()["last_synced"]
