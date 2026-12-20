from __future__ import annotations

import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, due, foreflight, mcp_server, notify

APP_NAME = os.environ.get("APP_NAME", "airworthy")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["APP_NAME"] = APP_NAME

_conn = None


def conn():
    global _conn
    if _conn is None:
        _conn = db.connect()
    return _conn


async def _notifier_loop():
    hour = int(os.environ.get("NOTIFY_HOUR", "7"))
    from datetime import datetime
    while True:
        if datetime.now().hour >= hour:
            await asyncio.to_thread(notify.run_daily, conn())
        await asyncio.sleep(1800)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_notifier_loop()) if os.environ.get("NOTIFY_DISABLED") != "1" else None
    # A fresh MCP app (and session manager) per startup: its manager can only run once.
    _mcp_auth.inner = mcp_server.http_app(_allowed)
    async with mcp_server.mcp.session_manager.run():
        yield
    if task:
        task.cancel()


class MCPAuth:
    """Guards the MCP endpoint. A request gets in with either:
    - Authorization: Bearer <API_TOKEN>  (Claude Code, or a connector with request headers), or
    - the secret URL /mcp/<MCP_URL_SECRET>/  (a Claude custom connector with no authentication).
    """

    def __init__(self):
        self.inner = None  # set at startup by lifespan()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        token = os.environ.get("API_TOKEN")
        secret = os.environ.get("MCP_URL_SECRET")
        path = scope.get("path", "")
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode()
        ok = False
        if secret and len(secret) >= 24 and path.rstrip("/").split("/")[-1] == secret:
            ok = True
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        elif token and secrets.compare_digest(auth.removeprefix("Bearer ").strip(), token):
            ok = True
        if not ok:
            body = b'{"error":"unauthorized"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.inner(scope, receive, send)


app = FastAPI(title=APP_NAME, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
mcp_server.bind(conn)
_allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
_mcp_auth = MCPAuth()
app.mount("/mcp", _mcp_auth)


def require_token(authorization: str = Header(default="")):
    token = os.environ.get("API_TOKEN")
    if not token:
        raise HTTPException(503, "API_TOKEN is not set on the server")
    if not secrets.compare_digest(authorization.removeprefix("Bearer ").strip(), token):
        raise HTTPException(401, "bad token")


def _f(v):
    v = (v or "").strip()
    return float(v) if v else None


def _i(v):
    v = (v or "").strip()
    return int(v) if v else None


def _s(v):
    v = (v or "").strip()
    return v or None


def _aircraft_or_404(tail):
    ac = db.aircraft_by_tail(conn(), tail)
    if ac is None:
        raise HTTPException(404, f"No aircraft {tail}")
    return ac


def render(request, name, **ctx):
    return templates.TemplateResponse(request, name, {"aircraft_list": db.all_aircraft(conn()), **ctx})


# --- pages -----------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    acs = db.all_aircraft(conn())
    if len(acs) == 1:
        return RedirectResponse(f"/a/{acs[0]['tail']}", 303)
    if not acs:
        return render(request, "setup.html")
    return render(request, "home.html", summaries=[(a, db.status_summary(conn(), a["id"])) for a in acs])


@app.post("/aircraft")
def add_aircraft(tail: str = Form(...), make_model: str = Form(""), engine: str = Form(""),
                 home_base: str = Form(""), hobbs: str = Form(""), tach: str = Form("")):
    db.create_aircraft(conn(), tail.strip(), _s(make_model), _s(engine), _s(home_base), _f(hobbs), _f(tach))
    return RedirectResponse(f"/a/{tail.strip().upper()}", 303)


@app.get("/a/{tail}", response_class=HTMLResponse)
def dashboard(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    s = db.status_summary(conn(), ac["id"])
    return render(request, "dashboard.html", ac=ac, s=s, recent=db.flights(conn(), ac["id"], 8), today=date.today())


@app.get("/a/{tail}/flights", response_class=HTMLResponse)
def flights_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    return render(request, "flights.html", ac=ac, flights=db.flights(conn(), ac["id"], 1000))


@app.post("/a/{tail}/flights")
def add_flight(tail: str, date_: str = Form(..., alias="date"), route_from: str = Form(""), route_to: str = Form(""),
               total_time: str = Form(""), hobbs_start: str = Form(""), hobbs_end: str = Form(""),
               tach_start: str = Form(""), tach_end: str = Form(""), oil_added_qt: str = Form(""),
               fuel_added_gal: str = Form(""), remarks: str = Form("")):
    ac = _aircraft_or_404(tail)
    db.upsert_flight(conn(), ac["id"], dict(
        date=date_, route_from=_s(route_from), route_to=_s(route_to), total_time=_f(total_time),
        hobbs_start=_f(hobbs_start), hobbs_end=_f(hobbs_end), tach_start=_f(tach_start), tach_end=_f(tach_end),
        oil_added_qt=_f(oil_added_qt), fuel_added_gal=_f(fuel_added_gal), remarks=_s(remarks)))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/flights", 303)


@app.post("/a/{tail}/flights/{fid}/delete")
def delete_flight(tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    conn().execute("DELETE FROM flights WHERE id = ? AND aircraft_id = ?", (fid, ac["id"]))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/flights", 303)


@app.get("/a/{tail}/items", response_class=HTMLResponse)
def items_page(request: Request, tail: str, edit: int | None = None):
    ac = _aircraft_or_404(tail)
    s = db.status_summary(conn(), ac["id"])
    editing = conn().execute("SELECT * FROM items WHERE id = ? AND aircraft_id = ?", (edit, ac["id"])).fetchone() if edit else None
    history = conn().execute("SELECT l.*, i.name FROM item_log l JOIN items i ON i.id = l.item_id "
                             "WHERE i.aircraft_id = ? ORDER BY l.done_date DESC LIMIT 50", (ac["id"],)).fetchall()
    return render(request, "items.html", ac=ac, s=s, editing=editing, history=history, today=date.today())


@app.post("/a/{tail}/items")
def save_item(tail: str, id: str = Form(""), name: str = Form(...), category: str = Form("inspection"),
              reference: str = Form(""), interval_months: str = Form(""), interval_days: str = Form(""),
              interval_hours: str = Form(""), meter: str = Form("tach"), end_of_month: str = Form(""),
              warn_days: str = Form("30"), warn_hours: str = Form("10"), last_done_date: str = Form(""),
              last_done_hours: str = Form(""), due_date_fixed: str = Form(""), due_hours_fixed: str = Form(""),
              notes: str = Form(""), active: str = Form("1")):
    ac = _aircraft_or_404(tail)
    db.save_item(conn(), dict(
        id=_i(id), aircraft_id=ac["id"], name=name.strip(), category=category, reference=_s(reference),
        interval_months=_i(interval_months), interval_days=_i(interval_days), interval_hours=_f(interval_hours),
        meter=meter, end_of_month=1 if end_of_month else 0, warn_days=_i(warn_days) or 30,
        warn_hours=_f(warn_hours) or 10, last_done_date=_s(last_done_date), last_done_hours=_f(last_done_hours),
        due_date_fixed=_s(due_date_fixed), due_hours_fixed=_f(due_hours_fixed), notes=_s(notes),
        active=1 if active == "1" else 0))
    return RedirectResponse(f"/a/{ac['tail']}/items", 303)


@app.post("/a/{tail}/items/{item_id}/signoff")
def sign_off(tail: str, item_id: int, done_date: str = Form(...), done_hours: str = Form(""),
             by_whom: str = Form(""), notes: str = Form(""), next_due_date: str = Form(""),
             next_due_hours: str = Form("")):
    ac = _aircraft_or_404(tail)
    db.sign_off_item(conn(), item_id, done_date, _f(done_hours), _s(by_whom), _s(notes), _s(next_due_date),
                     _f(next_due_hours))
    return RedirectResponse(f"/a/{ac['tail']}/items", 303)


@app.get("/a/{tail}/vor", response_class=HTMLResponse)
def vor_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    checks = conn().execute("SELECT * FROM vor_checks WHERE aircraft_id = ? ORDER BY date DESC", (ac["id"],)).fetchall()
    rows = [(c, due.vor_within_limits(c["method"], c["bearing_error"], c["bearing_error_2"])) for c in checks]
    return render(request, "vor.html", ac=ac, rows=rows, s=db.status_summary(conn(), ac["id"]),
                  methods=list(due.VOR_MAX_ERROR), limits=due.VOR_MAX_ERROR, today=date.today())


@app.post("/a/{tail}/vor")
def add_vor(tail: str, date_: str = Form(..., alias="date"), place: str = Form(""), method: str = Form(...),
            bearing_error: str = Form(""), bearing_error_2: str = Form(""), signed_by: str = Form(...),
            notes: str = Form("")):
    ac = _aircraft_or_404(tail)
    conn().execute("INSERT INTO vor_checks (aircraft_id, date, place, method, bearing_error, bearing_error_2, signed_by, notes) "
                   "VALUES (?,?,?,?,?,?,?,?)", (ac["id"], date_, _s(place), method, _f(bearing_error),
                                                _f(bearing_error_2), signed_by.strip(), _s(notes)))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/vor", 303)


@app.get("/a/{tail}/oil", response_class=HTMLResponse)
def oil_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    adds = conn().execute("SELECT * FROM oil_adds WHERE aircraft_id = ? ORDER BY date DESC", (ac["id"],)).fetchall()
    return render(request, "oil.html", ac=ac, s=db.status_summary(conn(), ac["id"]), adds=adds, today=date.today())


@app.post("/a/{tail}/oil")
def add_oil(tail: str, date_: str = Form(..., alias="date"), hours: str = Form(""), quarts: str = Form(...),
            oil_change: str = Form(""), notes: str = Form("")):
    ac = _aircraft_or_404(tail)
    conn().execute("INSERT INTO oil_adds (aircraft_id, date, hours, quarts, oil_change, notes) VALUES (?,?,?,?,?,?)",
                   (ac["id"], date_, _f(hours) if hours else db.current_hours(conn(), ac["id"])["tach"],
                    float(quarts), 1 if oil_change else 0, _s(notes)))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/oil", 303)


@app.get("/a/{tail}/squawks", response_class=HTMLResponse)
def squawks_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    rows = conn().execute("SELECT * FROM squawks WHERE aircraft_id = ? ORDER BY closed IS NOT NULL, opened DESC",
                          (ac["id"],)).fetchall()
    return render(request, "squawks.html", ac=ac, rows=rows, today=date.today())


@app.post("/a/{tail}/squawks")
def add_squawk(tail: str, opened: str = Form(...), title: str = Form(...), detail: str = Form(""),
               grounding: str = Form("")):
    ac = _aircraft_or_404(tail)
    conn().execute("INSERT INTO squawks (aircraft_id, opened, title, detail, grounding) VALUES (?,?,?,?,?)",
                   (ac["id"], opened, title.strip(), _s(detail), 1 if grounding else 0))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/squawks", 303)


@app.post("/a/{tail}/squawks/{sid}/close")
def close_squawk(tail: str, sid: int, closed: str = Form(...), resolution: str = Form("")):
    ac = _aircraft_or_404(tail)
    conn().execute("UPDATE squawks SET closed = ?, resolution = ? WHERE id = ? AND aircraft_id = ?",
                   (closed, _s(resolution), sid, ac["id"]))
    conn().commit()
    return RedirectResponse(f"/a/{ac['tail']}/squawks", 303)


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return render(request, "import.html", result=None)


@app.post("/import", response_class=HTMLResponse)
async def import_csv(request: Request, file: UploadFile = File(...)):
    text = (await file.read()).decode("utf-8", errors="replace")
    try:
        result = db.import_flights(conn(), foreflight.parse_csv(text))
        error = None
    except ValueError as e:
        result, error = None, str(e)
    return render(request, "import.html", result=result, error=error)


# --- JSON API (for the scheduled ForeFlight sync, Home Assistant, burnplan) --

@app.get("/api/status")
def api_status():
    """Unauthenticated on purpose so a Home Assistant REST sensor on the LAN can read it."""
    out = {}
    for ac in db.all_aircraft(conn()):
        s = db.status_summary(conn(), ac["id"])
        out[ac["tail"]] = {
            "status": s["worst"],
            "hours": s["hours"],
            "vor": {"status": s["vor"].status, "good_through": s["vor"].due_date and s["vor"].due_date.isoformat()},
            "oil": s["oil"],
            "open_squawks": len(s["squawks"]),
            "items": [{"name": it["name"], "status": d.status,
                       "due_date": d.due_date and d.due_date.isoformat(), "due_hours": d.due_hours,
                       "days_left": d.days_left, "hours_left": d.hours_left} for it, d in s["due_items"]],
        }
    return out


@app.post("/api/foreflight/entries", dependencies=[Depends(require_token)])
def api_foreflight_entries(payload: dict):
    """Body: {"entries": [...]} as returned by the ForeFlight connector's list_logbook_entries."""
    entries = payload.get("entries") or []
    mapped = [foreflight.from_connector(e) for e in entries if e.get("logbook_entry_id") and e.get("date")]
    return db.import_flights(conn(), mapped)


@app.post("/api/foreflight/csv", dependencies=[Depends(require_token)])
async def api_foreflight_csv(request: Request):
    text = (await request.body()).decode("utf-8", errors="replace")
    try:
        return db.import_flights(conn(), foreflight.parse_csv(text))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


@app.post("/api/notify", dependencies=[Depends(require_token)])
def api_notify(force: bool = False):
    return notify.run_daily(conn(), force=force)
