"""The flight log keeps up with edits in the ForeFlight logbook, and stays apart from planned flights."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import actions, db, foreflight, main, mcp_server, plans
from tests.test_plans import conn, entry, plan, save  # noqa: F401


def sync(c, *entries, since=None):
    out = db.import_flights(c, foreflight.approved(entries))
    if since:
        db.flag_gone(c, foreflight.listed(entries), since)
    return out


def rows(c):
    return [dict(r) for r in c.execute("SELECT * FROM flights ORDER BY id")]


def tach(c):
    return db.current_hours(c, 1)["tach"]


def test_edited_entry_updates_the_same_flight(conn):
    sync(conn, entry("a", "2026-12-05", remarks="Tach 1510.0, oil 1 qt"))
    assert sync(conn, entry("a", "2026-12-06", to="KCCC", hours=2.0, remarks="Tach 1510.0, oil 1 qt"))["updated"] == 1
    f, = rows(conn)
    assert (f["date"], f["route_to"], f["total_time"], f["oil_added_qt"]) == ("2026-12-06", "KCCC", 2.0, 1)


@pytest.mark.parametrize("fixed", [1505.5, 1512.0])
def test_tach_can_be_corrected_either_way(conn, fixed):
    sync(conn, entry("a", "2026-12-05", remarks="Tach 1510.0"))
    sync(conn, entry("a", "2026-12-05", remarks=f"Tach {fixed}"))
    assert tach(conn) == fixed


def test_reading_must_fit_the_flights_around_it(conn):
    sync(conn, entry("a", "2026-12-05", remarks="Tach 1510.0"), entry("b", "2026-12-07", remarks="Tach 1514.0"))
    sync(conn, entry("a", "2026-12-05", remarks="Tach 1520.0"))
    assert rows(conn)[0]["tach_end"] is None and tach(conn) == 1514.0
    sync(conn, entry("c", "2026-12-08", remarks="Hobbs 1.4"))
    assert rows(conn)[2]["hobbs_end"] is None


def test_cleared_field_clears_but_readings_entered_here_stay(conn):
    sync(conn, entry("a", "2026-12-05", remarks="oil 1 qt"))
    actions.log_meters(conn, 1, "2026-12-05", tach=1507.0)
    sync(conn, entry("a", "2026-12-05", remarks=None))
    f, = rows(conn)
    assert (f["remarks"], f["oil_added_qt"], f["tach_end"]) == (None, None, 1507.0)


def test_reading_corrected_here_survives_the_next_sync(conn):
    e = entry("a", "2026-12-05", remarks="Tach 1510.0")
    sync(conn, e)
    actions.log_meters(conn, 1, "2026-12-05", tach=1509.0)
    assert sync(conn, e)["unchanged"] == 1 and tach(conn) == 1509.0


def test_two_identical_legs_are_two_flights(conn):
    legs = entry("a", "2026-12-05", to="AAA", hours=1.0), entry("b", "2026-12-05", to="AAA", hours=1.0)
    assert sync(conn, *legs)["added"] == 2
    assert sync(conn, *legs)["unchanged"] == 2


def test_csv_flight_then_connector_edit(conn):
    f = foreflight.from_connector(entry("a", "2026-12-05"))
    db.import_flights(conn, [{**f, "source": "foreflight_csv", "source_key": "ffcsv:1", "tach_end": 1506.0}])
    sync(conn, entry("a", "2026-12-05"))
    sync(conn, entry("a", "2026-12-04", to="KCCC"))
    f, = rows(conn)
    assert (f["date"], f["route_to"], f["tach_end"]) == ("2026-12-04", "KCCC", 1506.0)


def test_deleted_entry_is_flagged_and_still_counts(conn):
    a, b = entry("a", "2026-12-05", remarks="Tach 1510.0"), entry("b", "2026-12-07", remarks="Tach 1514.0")
    old = entry("old", "2026-08-01")
    sync(conn, old, a, b, since="2026-01-01")
    sync(conn, a, since="2026-12-01")
    assert [f["source_key"] for f in db.gone_flights(conn, 1)] == ["ff:b"] and tach(conn) == 1514.0
    sync(conn, a, b, since="2026-12-01")  # it came back, or the list had been short
    assert not db.gone_flights(conn, 1)


def test_partial_list_flags_nothing(conn):
    sync(conn, entry("a", "2026-12-05"), entry("b", "2026-12-07"))
    sync(conn, entry("a", "2026-12-05"))
    assert not db.gone_flights(conn, 1)


def test_entry_moved_to_another_aircraft_or_back_to_draft(conn):
    a, b = entry("a", "2026-12-05"), entry("b", "2026-12-07")
    sync(conn, a, b)
    sync(conn, {**a, "aircraft": {"tail_number": "N99999"}}, {**b, "status": "draft"}, since="2026-12-01")
    assert [f["source_key"] for f in db.gone_flights(conn, 1)] == ["ff:a"]


def test_keep_and_remove_with_undo(conn):
    a, b = entry("a", "2026-12-05", remarks="Tach 1510.0"), entry("b", "2026-12-07", remarks="Tach 1514.0")
    sync(conn, a, b)
    assert actions.delete_flight(conn, 1, 2) is None  # still in ForeFlight, so it would only come back
    plans.save_burns(conn, [dict(key="k", tail="N12345", date="2026-12-07", route_from="AAA", route_to="BBB", gallons=20.0, minutes=90)])
    sync(conn, since="2026-12-01")
    actions.keep_flight(conn, 1, 1)
    sync(conn, since="2026-12-01")
    assert [f["id"] for f in db.gone_flights(conn, 1)] == [2]  # a kept flight isn't asked about again
    undo = actions.delete_flight(conn, 1, 2)
    assert tach(conn) == 1510.0
    assert db.undo(conn, undo) and tach(conn) == 1514.0
    assert conn.execute("SELECT flight_id FROM burns").fetchone()[0] == 2


def test_plans_and_flown_flights_stay_apart(conn):
    save(conn, plan())
    assert rows(conn) == [] and tach(conn) == 1500.0
    sync(conn, entry("a", "2026-12-05"))
    save(conn, complete_from="2026-12-01T00:00:00Z")
    assert len(rows(conn)) == 1 and not db.gone_flights(conn, 1)
    save(conn, plan("p2", "2026-12-09T15:00:00Z", local="2026-12-09"))
    sync(conn, since="2026-12-01")
    assert conn.execute("SELECT COUNT(*) FROM planned_flights").fetchone()[0] == 1


def test_pages_and_sync_result():
    day, soon = date.today().isoformat(), (date.today() + timedelta(days=2)).isoformat()
    with TestClient(main.app) as c:
        c.post("/aircraft", data={"tail": "N24680", "tach": "100"})
        base = "/a/N24680"
        e = {**entry("gone1", day, "KQQQ", "KRRR"), "aircraft": {"tail_number": "N24680"}}
        with db.scope():
            mcp_server.import_foreflight_entries([e], day)
            mcp_server.save_planned_flights([plan("later", soon + "T20:00:00Z", "N24680", "KXXX", "KYYY", soon)])
            assert mcp_server.import_foreflight_entries([], day)["no_longer_in_foreflight"]["N24680"][0]["route_to"] == "KRRR"
        flights, log = c.get(f"{base}/flights").text, c.get(f"{base}/flight-log").text
        assert "KYYY" in flights and "KRRR" not in flights
        assert "KRRR" in log and "KYYY" not in log and "No longer in your ForeFlight logbook" in log
        assert "no longer in your ForeFlight logbook" in c.get(base).text
        with db.scope():
            fid = db.gone_flights(db.current(), db.aircraft_by_tail(db.current(), "N24680")["id"])[0]["id"]
        assert "Flight kept" in c.post(f"{base}/flight-log/{fid}/keep").text
        assert "no longer in your ForeFlight logbook" not in c.get(base).text


def test_jobs_starting_together_can_both_upgrade_an_old_database(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    for i in range(10):
        path = str(tmp_path / f"{i}.db")
        c = db.connect(path)
        for col in ("imported", "gone"):
            c.execute(f"ALTER TABLE flights DROP COLUMN {col}")
        c.commit()
        c.close()
        with ThreadPoolExecutor(8) as ex:
            for done in [ex.submit(lambda: db.connect(path).close()) for _ in range(8)]:
                done.result()
        assert "gone" in {r["name"] for r in db.connect(path).execute("PRAGMA table_info(flights)")}
