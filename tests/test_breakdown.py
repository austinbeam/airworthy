import io
import json
import os
import sqlite3
import tempfile
import zipfile

os.environ.setdefault("TRACKER_DB", os.path.join(tempfile.mkdtemp(), "tracker.db"))
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["HOUSEKEEPING_DISABLED"] = "1"
os.environ.setdefault("API_TOKEN", "t")
os.environ.setdefault("MCP_URL_SECRET", "s" * 32)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import breakdown, db, logbook, main  # noqa: E402
from tests.test_mcp import call, init  # noqa: E402
from tests.test_records import conn, photo  # noqa: E402,F401

TEXT = "Changed oil and filter. Compression #1 76/80, #2 74/80, #3 72/80, #4 75/80. Filter P/N AA48110-2."
DOWN = {"title": "Oil change", "summary": "Compressions good", "system": "engine", "hobbs": 2341.4,
        "work": [{"head": "Servicing", "text": "Changed oil"}], "parts": [{"name": "Oil filter", "pn": "AA48110-2"}],
        "tests": [{"label": "Cyl 1", "value": "76/80"}]}


def test_reads_compressions_only_as_written():
    values = lambda t: [r["value"] for r in breakdown.compressions(t)]
    assert values(TEXT) == ["76/80", "74/80", "72/80", "75/80"]
    assert values("Compression #1 60, #2 64, #3 79, #4 74, #5 56, #6 46. Drained oil") == ["60", "64", "79", "74", "56", "46"]
    assert values("Lapped #4 valve, was 48/80. Replaced #1 and #2 plugs") == []


def test_signer():
    s = breakdown.signer
    assert s("J. Doe, A&P/IA 123 (Shop)") == {"name": "J. Doe", "ratings": ["A&P", "IA"], "rest": "123 (Shop)"}
    assert s("J. Doe, A&P 123 IA")["ratings"] == ["A&P", "IA"] and s("J. Doe, AP 123")["ratings"] == ["A&P"]
    assert s("Avionics Shop, Inc, CRS ABC1") == {"name": "Avionics Shop, Inc", "ratings": [], "rest": "CRS ABC1"}
    assert s(None)["name"] == ""


def test_bad_breakdowns_are_refused():
    for bad in ({"system": "wings"}, {"parts": [{"part": "Filter"}]}, {"tests": ["76/80"]}):
        with pytest.raises(ValueError):
            breakdown.clean(bad)


def test_older_database_gets_the_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("TRACKER_DB", str(path))
    db.connect().close()
    old = sqlite3.connect(path)
    for col in breakdown.FIELDS:
        old.execute(f"ALTER TABLE log_entries DROP COLUMN {col}")
    old.close()
    assert logbook.search(db.connect(), 1) == []


def test_loading_again_fills_in_missing_breakdowns_only(conn):  # noqa: F811
    entries = [{"file": "a.jpg", "page": 1, "date": "2026-01-02", "text": TEXT}, {"file": "a.jpg", "page": 1, "date": "2026-01-03", "text": "Fixed door"}]

    def load():
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("logbook.json", json.dumps({"files": [{"path": "a.jpg"}], "entries": entries}))
            z.writestr("a.jpg", photo().getvalue())
        out.seek(0)
        return logbook.import_bundle(conn, 1, out)
    assert load()["broken_down"] == 0
    conn.execute("UPDATE log_entries SET title = 'My title' WHERE text = 'Fixed door'")
    conn.execute("UPDATE log_entries SET text = text || ' Corrected.' WHERE id = 1")  # still the same entry
    entries[0].update(DOWN)
    entries[1]["title"] = "Door"
    n = load()
    assert (n["entries"], n["already_here"], n["broken_down"]) == (0, 2, 1)
    assert [e["title"] for e in logbook.search(conn, 1)] == ["My title", "Oil change"]
    # Part numbers, titles and results are searched, the names of the fields aren't.
    found = lambda w, **k: len(logbook.search(conn, 1, w, **k))
    assert found("servicing") == 1 and found("label") == 0 and found("", system="engine") == 1


def test_pages_and_claude():
    with TestClient(main.app) as c:
        c.post("/aircraft", data={"tail": "N13579", "tach": "100", "hobbs": "50"})
        base, aid = "/a/N13579", db.aircraft_by_tail(main.conn(), "N13579")["id"]
        r = c.post(f"{base}/entries", data={"text": TEXT, "date": "2026-01-02", "signed_by": "J. Doe, A&P 123"})
        eid = int(r.url.path.split("/")[-1])
        assert "76/80" in r.text and "As written" in r.text  # before anyone breaks it down
        form = {"id": eid, "text": TEXT, "date": "2026-01-02", "title": "Oil <change>", "system": "engine", "hobbs": "2341.4",
                "parts_name": ["Oil filter", ""], "parts_pn": ["AA48110-2", ""], "parts_sn": ["", ""], "work_head": [""], "work_text": [""]}
        r = c.post(f"{base}/entries", data=form)
        assert "Oil &lt;change&gt;" in r.text and "2,341.4" in r.text
        e = logbook.search(main.conn(), aid)[0]
        assert e["text"] == TEXT and e["parsed"]["parts"] == [{"name": "Oil filter", "pn": "AA48110-2"}] and not e["parsed"]["work"]
        r = c.get(f"{base}/logbook?system=engine")
        assert "Oil &lt;change&gt;" in r.text and "Nothing matches" in c.get(f"{base}/logbook?system=fuel").text

        url = "/mcp/" + "s" * 32
        init(c, url)
        call(c, url, "break_down_entry", {"entry_id": eid, "tail": "N13579", **DOWN})
        assert logbook.search(main.conn(), aid)[0]["parsed"]["title"] == "Oil change"
        call(c, url, "undo_last", {"tail": "N13579"})
        assert logbook.search(main.conn(), aid)[0]["title"] == "Oil <change>"
        call(c, url, "add_logbook_entries", {"tail": "N13579", "entries": [{"text": "Changed oil", "date": "2026-02-01", **DOWN}]})
        assert logbook.search(main.conn(), aid)[0]["hobbs"] == 2341.4
