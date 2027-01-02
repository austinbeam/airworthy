import os
import tempfile
from datetime import date

os.environ["TRACKER_DB"] = os.path.join(tempfile.mkdtemp(), "tracker.db")
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["HOUSEKEEPING_DISABLED"] = "1"
os.environ["API_TOKEN"] = "t"

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main  # noqa: E402
from tests.test_foreflight import CSV  # noqa: E402


def test_end_to_end():
    with TestClient(main.app) as c:
        assert "Add your aircraft" in c.get("/").text
        c.post("/aircraft", data={"tail": "n12345", "tach": "1490"})
        assert c.get("/", follow_redirects=False).headers["location"] == "/a/N12345"
        r = c.post("/a/N12345/import", files={"file": ("log.csv", CSV, "text/csv")})
        assert "Added 2" in r.text
        for page in ["", "/items", "/flights", "/flight-log", "/oil", "/vor", "/squawks"]:
            assert c.get(f"/a/N12345{page}").status_code == 200, page
        c.post("/a/N12345/vor", data={"date": "2026-12-01", "method": "VOT", "bearing_error": "2", "signed_by": "AB"})
        c.post("/a/N12345/squawks", data={"opened": "2026-12-01", "title": "Nav light out"})
        s = c.get("/api/status").json()["N12345"]
        assert s["hours"]["tach"] == 1503.0 and s["open_squawks"] == 1
        assert c.post("/api/foreflight/entries", json={"entries": []}).status_code == 401
        r = c.post("/api/foreflight/entries", headers={"Authorization": "Bearer t"}, json={"entries": []})
        assert r.json()["added"] == 0


def test_log_undo_and_guard():
    with TestClient(main.app) as c:
        c.post("/aircraft", data={"tail": "N98765", "tach": "100"})
        ac = main.db.aircraft_by_tail(main.conn(), "N98765")
        item = next(i for i, _ in main.db.items_with_due(main.conn(), ac["id"], main.date.today()) if "ELT" in i["name"] and i["interval_months"])
        base = "/a/N98765"
        assert "Confirm the" in c.get(base).text or "Date needed" in c.get(base).text

        # Sign-off returns to the page it came from, with a working Undo.
        r = c.post(f"{base}/items/{item['id']}/signoff", data={"done_date": "2026-12-01", "next": f"{base}/items"})
        assert r.url.path == f"{base}/items" and "Undo" in r.text
        undo_id = r.url.params["saved"]
        assert "Undone." in c.post(f"{base}/undo/{undo_id}", data={"next": base}).text
        row = main.conn().execute("SELECT * FROM items WHERE id = ?", (item["id"],)).fetchone()
        assert row["last_done_date"] is None
        assert main.conn().execute("SELECT COUNT(*) FROM item_log WHERE item_id = ?", (item["id"],)).fetchone()[0] == 0

        # An item belongs to one aircraft, and forms can't send people to another site.
        assert c.post(f"/a/N12345/items/{item['id']}/signoff", data={"done_date": "2026-12-01"}).status_code == 404
        r = c.post(f"{base}/oil", data={"date": "2026-12-01", "quarts": "1", "next": "https://evil.example"}, follow_redirects=False)
        assert r.headers["location"].startswith(base)

        # A failed VOR check is recorded but doesn't count.
        c.post(f"{base}/vor", data={"date": main.date.today().isoformat(), "method": "VOT", "bearing_error": "5", "signed_by": "AB"})
        assert main.db.last_vor(main.conn(), ac["id"]) is None

        # Grounding squawk blocks both; markup in titles is escaped.
        text = c.post(f"{base}/squawks", data={"title": "<b>Mag</b>", "grounding": "1", "next": base}).text
        assert "&lt;b&gt;Mag" in text and "<b>Mag" not in text
        assert c.get("/api/status").json()["N98765"]["vfr"]["status"] == "overdue"

        # The pages have no sign-in, so a public address doesn't get them.
        public = {"cf-connecting-ip": "203.0.113.9"}
        assert c.get(base, headers=public).status_code == 404
        assert c.get("/api/status", headers=public).status_code == 404
        assert c.post("/api/foreflight/entries", headers=public, json={"entries": []}).status_code == 401
        assert c.post("/mcp/", headers=public, json={}).status_code == 401
        assert c.post(f"{base}/oil", headers={"sec-fetch-site": "cross-site"}, data={"date": "2026-12-01", "quarts": "1"}).status_code == 403


def test_vor_check_moves_up_on_upkeep_when_it_needs_doing():
    with TestClient(main.app) as c:
        if not db.aircraft_by_tail(main.conn(), "N888VR"):
            db.create_aircraft(main.conn(), "N888VR", tach_base=100.0)
        page = "/a/N888VR/items"
        html = c.get(page).text
        assert html.count(">VOR check</a></h3>") == 1 and "<h2>VOR</h2>" not in html
        c.post("/a/N888VR/vor", data={"date": date.today().isoformat(), "method": "VOT", "bearing_error": "1", "signed_by": "AB"})
        html = c.get(page).text
        assert html.count(">VOR check</a></h3>") == 1 and "<h2>VOR</h2>" in html


def test_theme_buttons_on_pages_with_and_without_an_aircraft(monkeypatch):
    with TestClient(main.app) as c:
        for page in ("/aircraft", "/a/N12345"):  # made by test_end_to_end
            html = c.get(page).text
            assert html.count("data-theme-pick") == 1 and "data-domain" not in html
        monkeypatch.setitem(main.templates.env.globals, "THEME_DOMAIN", "example.com")
        assert 'data-domain="example.com"' in c.get("/aircraft").text
