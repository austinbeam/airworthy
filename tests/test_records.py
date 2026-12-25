import io
import json
import os
import sqlite3
import zipfile
from datetime import date

import pytest
from PIL import Image

os.environ["TRACKER_DB"] = ":memory:"
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["HOUSEKEEPING_DISABLED"] = "1"
os.environ["API_TOKEN"] = "t"

from fastapi.testclient import TestClient  # noqa: E402

from app import advisories, backup, costs, db, library, logbook, main  # noqa: E402

TODAY = date(2026, 12, 1)


def photo(color="white", size=(300, 400), rotate=1):
    im, out = Image.new("RGB", size, color), io.BytesIO()
    exif = im.getexif()
    exif[0x0112] = rotate
    im.save(out, "JPEG", exif=exif)
    out.seek(0)
    return out


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("TRACKER_DB", str(tmp_path / "data" / "tracker.db"))
    c = db.connect()
    db.create_aircraft(c, "N12345", "Piper PA-28-181", "Lycoming O-360-A4M", None, 100, 1000)
    return c


def test_photos_become_pages_the_right_way_up(conn):
    fid, new = library.add(conn, 1, [photo(), photo(rotate=6)], "Airframe", "logbook", "airframe")
    f = conn.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
    assert new and f["pages"] == 2 and f["mime"] == "application/pdf"
    assert Image.open(library.page_image(f, 1, 360)).size == (360, 480)
    assert Image.open(library.page_image(f, 2, 360)).size == (360, 270)
    assert library.add(conn, 1, [library.path_of(f).open("rb")], "Again")[1] is False
    assert not list(library.folder().glob("*.part"))


@pytest.mark.parametrize("data", [b"<html><script>", b"", b"%PDF-1.4 broken", b"\xff\xd8\xff broken", b"\0\0\0\x18ftypheic"])
def test_bad_uploads_are_refused(conn, data):
    with pytest.raises(ValueError):
        library.add(conn, 1, [io.BytesIO(data)], "Bad")
    assert not list(library.folder().glob("*.part"))


def test_suggested_links():
    items = [{"id": 1, "name": "AD 78-23-01 drain", "reference": None}, {"id": 2, "name": "Annual inspection", "reference": None},
             {"id": 3, "name": "ELT inspection", "reference": "14 CFR 91.207(d)"}, {"id": 4, "name": "Oil change", "reference": None}]
    assert logbook.suggest(items, "C/W AD 1978-23-01. I certify this annual inspection") == [1, 2]
    assert logbook.suggest(items, "Inspected ELT IAW 91.207(d)(1)") == [3]
    assert logbook.suggest(items, "Changed oil and filter") == [4]
    assert logbook.suggest(items, "Replaced left tire") == []


def test_bundle_loads_once(conn):
    data = {"files": [{"path": "a.jpg", "title": "Airframe", "book": "airframe", "read_pages": [1]}],
            "entries": [{"file": "a.jpg", "page": 1, "book": "airframe", "date": "2026-01-02", "tach": 990.0, "text": "Annual inspection done"}],
            "ads": [{"number": "2020-26-16", "title": "Wing spar", "status": "done", "note": "See log", "effective": "2021-02-16"}]}

    def bundle():
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("logbook.json", json.dumps(data))
            z.writestr("a.jpg", photo().getvalue())
        out.seek(0)
        return out
    first = logbook.import_bundle(conn, 1, bundle())
    assert (first["files"], first["entries"], first["links"], first["ads"]) == (1, 1, 1, 1)
    again = logbook.import_bundle(conn, 1, bundle())
    assert (again["files"], again["entries"], again["ads"], again["already_here"]) == (0, 0, 0, 1)
    data["entries"].append({"text": "x", "date": "not a date"})
    with pytest.raises(ValueError):
        logbook.import_bundle(conn, 1, bundle())
    assert conn.execute("SELECT COUNT(*) FROM log_entries").fetchone()[0] == 1


def test_backup_restores(conn, monkeypatch, tmp_path):
    library.add(conn, 1, [photo()], "Page")
    conn.commit()
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "elsewhere"))
    out = backup.run(conn, TODAY)
    assert sqlite3.connect(out).execute("SELECT tail FROM aircraft").fetchone()[0] == "N12345"
    assert backup.separate() and len(list((tmp_path / "elsewhere" / "files").iterdir())) == 1
    assert backup.run(conn, TODAY) is None and backup.latest() == TODAY.isoformat()
    for i in range(1, 29):
        backup.run(conn, date(2026, 11, i))
    days = sorted(p.stem[8:] for p in (tmp_path / "elsewhere").glob("tracker-*.db"))
    assert len(days) == 15 and "2026-11-01" in days
    z = zipfile.ZipFile(backup.zip_all(conn))
    assert "tracker.db" in z.namelist() and any(n.startswith("files/") for n in z.namelist())


def test_clocks_follow_the_meter(conn):
    db.set_clock(conn, 1, "engine", 500, "tach", 1000)
    db.upsert_flight(conn, 1, dict(date="2026-11-01", tach_start=1000, tach_end=1012.5, total_time=13))
    assert db.clocks(conn, 1)["engine"]["now"] == 512.5
    db.upsert_flight(conn, 1, dict(date="2026-11-20", tach_start=0, tach_end=2.0))  # new meter
    assert db.clocks(conn, 1)["engine"]["stale"]


def test_costs():
    e = lambda **k: {"monthly": 0, "ended": None, "category": "fuel", **k}
    start = date(2025, 12, 1)
    assert costs.times(e(date="2026-11-01"), start, TODAY) == 1
    assert costs.times(e(date="2025-11-30"), start, TODAY) == 0
    assert costs.times(e(date="2026-08-31", monthly=1), start, TODAY) == 4  # Aug 31, Sep 30, Oct 31, Nov 30
    assert costs.times(e(date="2026-08-31", monthly=1, ended="2026-10-01"), start, TODAY) == 2
    ac = {"overhaul_cost": 40000, "overhaul_hours": 2000}
    s = costs.summary([e(date="2026-11-01", amount=900), e(date="2026-11-01", amount=5000, category="upgrade")],
                      [{"date": "2026-11-01", "total_time": 9}], ac, {"now": 500}, TODAY)
    assert s["per_hour"] == 100 and s["reserve"] == 10000 and s["engine_left"] == 1500


def test_ad_watch(conn):
    ac = db.aircraft_by_tail(conn, "N12345")
    assert advisories.terms(ac) == ["PA-28-181", "O-360-A4M"]
    advisories.record(conn, 1, "2020-26-16", "Wing spar", "done")
    doc = lambda n, day, kind="Rule": dict(document_number=n, title="Airworthiness Directives; Piper", abstract="", html_url="https://x/" + n,
                                           publication_date=day, type=kind)
    found = [doc("a", "2021-01-15"), doc("b", "2010-01-01"), doc("c", "2026-11-20", "Proposed Rule")]
    n = advisories.check(conn, ac, TODAY, find=lambda t, s: found if t == "PA-28-181" else [], number=lambda d: {"a": "2020-26-16"}.get(d["document_number"]))
    rows = {r["document"]: r for r in advisories.notices(conn, 1)}
    assert n == 1 and rows["c"]["status"] == "new" and rows["b"]["status"] == "earlier"
    assert rows["a"]["status"] == "done" and rows["a"]["url"]  # merged with the record, not repeated
    found.append(doc("d", "2026-11-25"))
    assert advisories.check(conn, ac, TODAY, find=lambda t, s: found if t == "PA-28-181" else [], number=lambda d: "2026-20-01") == 1


def test_pages_and_photo_signoff():
    with TestClient(main.app) as c:
        c.post("/aircraft", data={"tail": "N24680", "tach": "100", "hobbs": "50"})
        base, conn = "/a/N24680", main.conn()
        aid = db.aircraft_by_tail(conn, "N24680")["id"]
        item = conn.execute("SELECT * FROM items WHERE aircraft_id = ? AND name = 'Annual inspection'", (aid,)).fetchone()["id"]
        up = [("photo", ("p.jpg", photo("blue"), "image/jpeg"))]
        r = c.post(f"{base}/items/{item}/signoff", data={"done_date": "2026-11-01", "next": f"{base}/items"}, files=up)
        assert "See the logbook entry" in r.text
        entry = logbook.entries_for(conn, "item", item)[0]
        for path in ["/logbook", "/logbook?q=annual", f"/entries/{entry['id']}", f"/files/{entry['file_id']}", f"/files/{entry['file_id']}/1",
                     f"/files/{entry['file_id']}/1.jpg?w=360", f"/files/{entry['file_id']}/original", "/more", "/costs", "/details", "/ads",
                     "/packet", "/backups", f"/items/{item}", "/entries/new"]:
            assert c.get(base + path).status_code == 200, path
        assert c.get(f"/a/N12345/files/{entry['file_id']}").status_code == 404  # another aircraft's file
        # A bad photo stops the whole sign-off.
        r = c.post(f"{base}/items/{item}/signoff", data={"done_date": "2026-11-05"}, files=[("photo", ("p.jpg", b"nope", "image/jpeg"))])
        assert r.status_code == 400 and "Upload a PDF" in r.text
        assert conn.execute("SELECT last_done_date FROM items WHERE id = ?", (item,)).fetchone()[0] == "2026-11-01"
        # Undo removes the entry, the file and the links together.
        last = conn.execute("SELECT MAX(id) FROM undo").fetchone()[0]
        c.post(f"{base}/undo/{last}", data={"next": base})
        assert not logbook.entries_for(conn, "item", item) and not logbook.search(conn, aid)
        # Editing an entry and undoing it puts the old links back.
        r = c.post(f"{base}/entries", data={"text": "Annual inspection", "date": "2026-11-02"})
        eid = int(r.url.path.split("/")[-1])
        r = c.post(f"{base}/entries", data={"id": eid, "text": "Changed", "links_shown": "1"})
        assert logbook.search(conn, aid)[0]["items"] == []
        c.post(f"{base}/undo/{r.url.params['saved']}", data={"next": base})
        assert [i["id"] for i in logbook.search(conn, aid)[0]["items"]] == [item]
        c.post(f"{base}/entries/{eid}/use/{item}")
        assert conn.execute("SELECT last_done_date FROM items WHERE id = ?", (item,)).fetchone()[0] == "2026-11-02"
