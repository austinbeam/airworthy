import json
import os
import tempfile

os.environ.setdefault("TRACKER_DB", os.path.join(tempfile.mkdtemp(), "tracker.db"))
os.environ["NOTIFY_DISABLED"] = "1"
os.environ["HOUSEKEEPING_DISABLED"] = "1"
os.environ["API_TOKEN"] = "t"
os.environ["MCP_URL_SECRET"] = "s" * 32

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main  # noqa: E402

H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def rpc(c, url, method, params=None, headers=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return c.post(url, json=body, headers={**H, **(headers or {})})


def init(c, url, headers=None):
    return rpc(c, url, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "t", "version": "1"}}, headers)


def call(c, url, name, args, headers=None):
    r = rpc(c, url, "tools/call", {"name": name, "arguments": args}, headers, id_=2)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    if "structuredContent" in res:
        return res["structuredContent"]
    return json.loads(res["content"][0]["text"])


def test_mcp_auth_and_tools():
    with TestClient(main.app) as c:
        if not db.aircraft_by_tail(main.conn(), "N54321"):
            db.create_aircraft(main.conn(), "N54321", tach_base=1500.0, hobbs_base=800.0)
        assert init(c, "/mcp/").status_code == 401
        assert init(c, "/mcp/", {"Authorization": "Bearer wrong"}).status_code == 401
        assert init(c, "/mcp/" + "x" * 32 + "/").status_code == 401
        secret_url = "/mcp/" + "s" * 32 + "/"
        assert init(c, secret_url).status_code == 200
        bearer = {"Authorization": "Bearer t"}
        assert init(c, "/mcp/", bearer).status_code == 200

        tools = {t["name"] for t in rpc(c, secret_url, "tools/list").json()["result"]["tools"]}
        assert {"get_status", "sign_off_item", "log_vor_check", "add_squawk", "import_foreflight_entries"} <= tools

        st = call(c, secret_url, "get_status", {"tail": "N54321"})
        assert st["hours"]["tach"] == 1500.0
        r = call(c, secret_url, "sign_off_item", {"item": "oil change", "done_date": "2026-12-01",
                                                  "done_hours": 1500.0, "tail": "N54321"})
        assert r["signed_off"] == "Oil change" and r["due_hours"] == 1550.0
        v = call(c, "/mcp/", "log_vor_check", {"check_date": "2026-12-15", "method": "VOT", "bearing_error": 2,
                                               "signed_by": "AB", "tail": "N54321"}, bearer)
        assert v["within_limits"] is True and v["good_through"] == "2027-01-14"
        sq = call(c, secret_url, "add_squawk", {"title": "Nav light out", "tail": "N54321"})
        assert call(c, secret_url, "close_squawk", {"squawk_id": sq["id"], "resolution": "Bulb", "tail": "N54321"})["closed"]
        imp = call(c, secret_url, "import_foreflight_entries", {"entries": [
            {"logbook_entry_id": "e1", "date": "2026-12-16", "route": {"from": "KAAA", "to": "KBBB"},
             "aircraft": {"tail_number": "N54321"}, "total_hours": 1.2}]})
        assert imp["added"] == 1
