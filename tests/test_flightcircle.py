from datetime import date

from app import db, flightcircle

FLIGHTS = """"Check-in Date",User,"Tail Number",Tach-Out,Tach-In,Hobbs-Out,Hobbs-In,"Hobbs Total","Reservation Type",Route,"Depart Date","Public Notes","Private Notes"
"2026-01-02 17:00:00",,N12345,1000.00,1000.20,500.00,500.30,0.30,Maintenance,,"2026-01-02 06:00:00","Maintenance Notes: Oil changed",
"2026-01-10 12:00:00","Pat Pilot",N12345,1000.20,1010.20,500.30,511.30,11.00,Primary,"KAAA KBBB","2026-01-10 08:00:00",Trip,
"2026-01-20 12:00:00","Pat Pilot",N12345,1010.20,1020.20,511.30,522.30,11.00,Primary,,"2026-01-20 08:00:00",,
"""
RESERVATIONS = """Start,End,Type,User,Tail#,Check-in Date,Hobbs-Out,Hobbs-In,Tach-Out,Tach-In,Status
"2026-01-10 08:00:00","2026-01-10 12:00:00",Primary,"Pat Pilot",N12345,"2026-01-10 12:00:00",500.30,511.30,1000.20,1010.20,"Checked In"
"""
SERVICE = """"Date","Tail Number","User","Service","Value","Total Value","Last Tach"
"01/02/2026 08:00","N12345","Pat Pilot","Oil Added",8,,999.8
"01/10/2026 12:00","N12345","Pat Pilot","Oil Added",1,,1010.2
"01/20/2026 12:00","N12345","Pat Pilot","Oil Added",2,,1020.2
"01/20/2026 12:00","N12345","Pat Pilot","Fuel Added",30,,1020.2
"""
MAINT = """Tail#,"Aircraft Name",Reminder,Category,Source,"Source Number","Source Reference URL","Current Meter","Next Meter","Meter Remaining","Last Date","Due Date","Days Remaining",Notes
N12345,Six,"Annual Inspection","General / Other",General,,,,,,07/28/2026,08/01/2027,,
N12345,Six,"Magneto 500hr - Left",Engine,General,,,1020,1400.00,380,,,,
N12345,Six,"Replace Nose Tire","General / Other",General,,,1020,1015.00,-5,,,,
N12345,Six,"VOR Check",Avionics,General,,,,,,12/01/2026,12/31/2026,,
"""
SQUAWKS = """Created,User,"Tail Number",Make,Model,Status,Description,"Actions Taken"
"2026-01-05 10:00:00","Pat Pilot",N12345,Piper,PA-32,"Verified and Repaired","Nav light out. Left side.","Replaced bulb"
"2026-01-06 10:00:00","Pat Pilot",N12345,Piper,PA-32,"Open","Door seal torn",
"""
AIRCRAFT = """"Tail #","Aircraft","Hobbs","Tach","Total Hobbs","Total Tach","Oil Added","Fuel Added"
"N12345","Six",522.30,"1,020.20",22,20,11,30
"""


def test_import_bundle(tmp_path):
    for name, text in [("a_res.csv", RESERVATIONS), ("b_flights.csv", FLIGHTS), ("service.csv", SERVICE),
                       ("maint.csv", MAINT), ("sq.csv", SQUAWKS), ("ac.csv", AIRCRAFT)]:
        (tmp_path / name).write_text(text)
    c = db.connect(":memory:")
    r = flightcircle.run(tmp_path, "n12345", c)
    assert r["flights"]["added"] == 3  # from the flights report, not the reservations export
    assert r["oil_changes"] == 1 and r["oil_adds"] == 2  # the 8 qt at the oil change is skipped
    aid = db.aircraft_by_tail(c, "N12345")["id"]
    s = db.status_summary(c, aid, date(2026, 12, 20))
    assert s["hours"] == {"hobbs": 522.3, "tach": 1020.2}
    items = {it["name"]: d for it, d in s["due_items"]}
    assert items["Annual inspection"].due_date == date(2027, 7, 31)
    assert items["Magneto 500 hr, left"].due_hours == 1400.0
    assert items["Nose tire"].status == "overdue"
    assert "VOR Check" not in items and s["vor"].due_date == date(2026, 12, 31)
    assert [q["title"] for q in s["squawks"]] == ["Door seal torn"]
    assert s["oil"]["overall"] == round(3 / 20.2, 3)
    # Running again changes nothing.
    r2 = flightcircle.run(tmp_path, "N12345", c)
    assert r2["flights"]["unchanged"] == 3 and r2["squawks"] == 0
    assert c.execute("SELECT COUNT(*) FROM oil_adds").fetchone()[0] == 3


def test_signoff_rolls_interval_and_clears_carried_over_due():
    c = db.connect(":memory:")
    aid = db.create_aircraft(c, "N12345", seed_items=False)
    iid = db.save_item(c, dict(aircraft_id=aid, name="Oil change", interval_hours=50, interval_months=4,
                               due_hours_fixed=1000.0))
    db.sign_off_item(c, iid, "2026-12-01", 1001.0)
    it = c.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    assert it["due_hours_fixed"] is None and it["last_done_hours"] == 1001.0
    tire = db.save_item(c, dict(aircraft_id=aid, name="Nose tire", due_hours_fixed=900.0))
    db.sign_off_item(c, tire, "2026-12-01", 1001.0, next_due_hours=1500.0)
    assert c.execute("SELECT due_hours_fixed FROM items WHERE id = ?", (tire,)).fetchone()[0] == 1500.0
