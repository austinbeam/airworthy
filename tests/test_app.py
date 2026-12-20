import os

os.environ["TRACKER_DB"] = ":memory:"
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["API_TOKEN"] = "t"

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from tests.test_foreflight import CSV  # noqa: E402


def test_end_to_end():
    with TestClient(main.app) as c:
        assert "Add your aircraft" in c.get("/").text
        c.post("/aircraft", data={"tail": "n12345", "tach": "1490"})
        assert c.get("/", follow_redirects=False).headers["location"] == "/a/N12345"
        r = c.post("/import", files={"file": ("log.csv", CSV, "text/csv")})
        assert "Added 2" in r.text
        for page in ["", "/items", "/flights", "/oil", "/vor", "/squawks"]:
            assert c.get(f"/a/N12345{page}").status_code == 200, page
        c.post("/a/N12345/vor", data={"date": "2026-12-01", "method": "VOT", "bearing_error": "2", "signed_by": "AB"})
        c.post("/a/N12345/squawks", data={"opened": "2026-12-01", "title": "Nav light out"})
        s = c.get("/api/status").json()["N12345"]
        assert s["hours"]["tach"] == 1503.0 and s["open_squawks"] == 1
        assert c.post("/api/foreflight/entries", json={"entries": []}).status_code == 401
        r = c.post("/api/foreflight/entries", headers={"Authorization": "Bearer t"}, json={"entries": []})
        assert r.json()["added"] == 0
