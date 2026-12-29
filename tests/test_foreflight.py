from app import db, foreflight

CSV = """ForeFlight Logbook Import,,,,,
,,,,,
Aircraft Table,,,,,
AircraftID,TypeCode,Year,Make,Model,Category
N12345,PA32,1968,Piper,PA-32-300,airplane
,,,,,
Flights Table,,,,,
Date,AircraftID,From,To,Route,TimeOut,TimeIn,TotalTime,HobbsStart,HobbsEnd,TachStart,TachEnd,AllLandings,PilotComments,[Numeric]Oil Added (qt)
2026-12-01,N12345,KAAA,KBBB,,1400,1530,1.5,2000.0,2001.6,1500.0,1501.3,1,First,
2026-12-05,N12345,KBBB,KAAA,,0900,1100,2.0,2001.6,2003.7,1501.3,1503.0,1,Back,1
2026-12-06,N99999,KAAA,KCCC,,0900,1000,1.0,,,,,1,Rental,
"""


def test_parse_csv():
    rows = foreflight.parse_csv(CSV)
    assert len(rows) == 3
    assert rows[1]["tach_end"] == 1503.0 and rows[1]["oil_added_qt"] == 1.0
    assert rows[0]["oil_added_qt"] is None


def test_import_is_idempotent_and_skips_unknown_tails():
    c = db.connect(":memory:")
    aid = db.create_aircraft(c, "N12345", tach_base=1490.0)
    r = db.import_flights(c, foreflight.parse_csv(CSV))
    assert (r["added"], r["skipped"], r["skipped_tails"]) == (2, 1, ["N99999"])
    r = db.import_flights(c, foreflight.parse_csv(CSV))
    assert (r["added"], r["unchanged"]) == (0, 2)
    assert db.current_hours(c, aid) == {"hobbs": 2003.7, "tach": 1503.0}


def test_connector_entry_merges_with_csv_flight():
    c = db.connect(":memory:")
    db.create_aircraft(c, "N12345")
    db.import_flights(c, foreflight.parse_csv(CSV))
    entry = {"logbook_entry_id": "abc", "date": "2026-12-05", "route": {"from": "KBBB", "to": "KAAA"},
             "aircraft": {"tail_number": "N12345"}, "total_hours": 2.0, "remarks": "Back home",
             "events": [{"type": "landing", "count": 1}]}
    r = db.import_flights(c, [foreflight.from_connector(entry)])
    assert r["updated"] == 1 and r["added"] == 0


def test_replaced_hobbs_meter_takes_over():
    c = db.connect(":memory:")
    aid = db.create_aircraft(c, "N12345", hobbs_base=766.8, tach_base=3951.0)
    db.upsert_flight(c, aid, dict(date="2027-02-01", hobbs_start=4400.0, hobbs_end=4401.2,
                                  tach_start=3951.0, tach_end=3952.0))
    assert db.current_hours(c, aid) == {"hobbs": 4401.2, "tach": 3952.0}
    db.upsert_flight(c, aid, dict(date="2027-02-05", hobbs_start=None, tach_start=3952.0, tach_end=3953.1))
    assert db.current_hours(c, aid)["hobbs"] == 4401.2


def test_blank_meters_exported_as_zero_are_not_readings():
    text = ("Flights Table\nDate,AircraftID,From,To,TotalTime,HobbsStart,HobbsEnd,TachStart,TachEnd,PilotComments\n"
            "2026-12-05,N12345,AAA,BBB,1.6,810.0,811.6,0.0,0.0,\n2026-12-06,N12345,AAA,BBB,1.6,0.0,0.0,0.0,0.0,Tach 1511.2\n")
    a, b = foreflight.parse_csv(text)
    assert (a["hobbs_end"], a["tach_start"], a["tach_end"]) == (811.6, None, None)
    assert (b["hobbs_end"], b["tach_end"]) == (None, 1511.2)
