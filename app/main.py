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

from . import actions, db, due, foreflight, insights, mcp_server, notify

APP_NAME = os.environ.get("APP_NAME", "airworthy")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["APP_NAME"] = APP_NAME
# Browsers keep the stylesheet and script until an update changes them.
templates.env.globals["ASSET_VERSION"] = int(max(f.stat().st_mtime for f in (HERE / "static").glob("app.*")))
templates.env.globals["show"] = lambda d: insights.day(date.fromisoformat(d) if isinstance(d, str) else d, date.today())
templates.env.globals["month"] = lambda d: insights.month(d, date.today())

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


@app.middleware("http")
async def guard(request: Request, call_next):
    """The pages have no sign-in, so a public hostname only gets the token-protected parts.

    Requests count as public when they arrive through Cloudflare or on a host in
    MCP_ALLOWED_HOSTS. Set PUBLIC_UI=1 once a sign-in (such as Cloudflare Access) is in front.
    """
    path = request.url.path
    public = "cf-connecting-ip" in request.headers or request.url.hostname in _allowed
    if public and os.environ.get("PUBLIC_UI") != "1" and path != "/mcp" \
            and not path.startswith(("/mcp/", "/api/foreflight/")):
        return JSONResponse({"error": "not available on this address"}, 404)
    # Browsers label requests that another website triggered; none of those should change anything here.
    if request.method == "POST" and path.startswith(("/a/", "/aircraft")) \
            and request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"error": "cross-site request refused"}, 403)
    return await call_next(request)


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


# --- pages -----------------------------------------------------------------

def page(request, name, ac, status=200, **ctx):
    """Render a page for one aircraft, with everything the logging sheets need."""
    signer = conn().execute("SELECT signed_by FROM vor_checks WHERE aircraft_id = ? AND method != 'unknown' "
                            "ORDER BY id DESC LIMIT 1", (ac["id"],)).fetchone()
    toast = undo_id = None
    if request.query_params.get("saved", "").isdigit():
        r = conn().execute("SELECT * FROM undo WHERE id = ?", (int(request.query_params["saved"]),)).fetchone()
        if r:
            toast, undo_id = r["label"], r["id"]
    elif "undone" in request.query_params:
        toast = "Undone." if request.query_params["undone"] == "1" else "Can't undo: something newer was logged."
    return templates.TemplateResponse(request, name, {
        "ac": ac, "s": db.status_summary(conn(), ac["id"]), "today": date.today(), "toast": toast, "undo_id": undo_id,
        "signer": signer["signed_by"] if signer else "", "vor_limits": due.VOR_MAX_ERROR,
        "vor_labels": VOR_LABELS, **ctx}, status_code=status)


VOR_LABELS = {"VOT": "VOT", "ground checkpoint": "Ground point", "airborne checkpoint": "Airborne point",
              "airborne radial": "Airborne radial", "dual VOR": "Dual VOR"}


def back(tail: str, next_: str, **params):
    """Return to the page a form came from. Only this aircraft's own pages are allowed."""
    home_ = f"/a/{tail}"
    where = next_ if next_ == home_ or (next_.startswith(home_ + "/") and "\\" not in next_) else home_
    query = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
    return RedirectResponse(where.split("?")[0] + (f"?{query}" if query else ""), 303)


def _day(v: str) -> str:
    try:
        return date.fromisoformat(v.strip()).isoformat()
    except ValueError:
        raise HTTPException(422, f"'{v}' isn't a date")


@app.get("/", response_class=HTMLResponse)
def home():
    acs = db.all_aircraft(conn())
    return RedirectResponse(f"/a/{acs[0]['tail']}" if len(acs) == 1 else "/aircraft", 303)


@app.get("/aircraft", response_class=HTMLResponse)
def aircraft_page(request: Request):
    acs = db.all_aircraft(conn())
    return templates.TemplateResponse(request, "aircraft.html", {
        "summaries": [(a, db.status_summary(conn(), a["id"])) for a in acs]})


@app.post("/aircraft")
def add_aircraft(tail: str = Form(...), make_model: str = Form(""), engine: str = Form(""),
                 home_base: str = Form(""), hobbs: str = Form(""), tach: str = Form("")):
    tail = tail.strip().upper()
    if db.aircraft_by_tail(conn(), tail) is None:
        db.create_aircraft(conn(), tail, _s(make_model), _s(engine), _s(home_base), _f(hobbs), _f(tach))
    return RedirectResponse(f"/a/{tail}", 303)


@app.get("/a/{tail}", response_class=HTMLResponse)
def today_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    s = db.status_summary(conn(), ac["id"])
    return page(request, "today.html", ac, s=s, tab="today",
                headline=insights.headline(s["vfr"], s["ifr"]),
                tape=insights.tape(s["views"], s["hours"]["tach"]),
                visit=insights.shop_visit(s["views"], date.today()))


@app.get("/a/{tail}/items", response_class=HTMLResponse)
def upkeep_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    history = conn().execute("SELECT l.*, i.name FROM item_log l JOIN items i ON i.id = l.item_id "
                             "WHERE i.aircraft_id = ? ORDER BY l.done_date DESC, l.id DESC LIMIT 50", (ac["id"],)).fetchall()
    hidden = conn().execute("SELECT * FROM items WHERE aircraft_id = ? AND active = 0 ORDER BY name", (ac["id"],)).fetchall()
    return page(request, "upkeep.html", ac, tab="upkeep", history=history, hidden=hidden)


def _item_or_404(ac, item_id: int):
    it = conn().execute("SELECT * FROM items WHERE id = ? AND aircraft_id = ?", (item_id, ac["id"])).fetchone()
    if it is None:
        raise HTTPException(404, "No such item")
    return it


@app.get("/a/{tail}/items/new", response_class=HTMLResponse)
def new_item_page(request: Request, tail: str):
    return page(request, "item.html", _aircraft_or_404(tail), tab="upkeep", it=None, log=[])


@app.get("/a/{tail}/items/{item_id}", response_class=HTMLResponse)
def item_page(request: Request, tail: str, item_id: int):
    ac = _aircraft_or_404(tail)
    log = conn().execute("SELECT * FROM item_log WHERE item_id = ? ORDER BY done_date DESC, id DESC", (item_id,)).fetchall()
    return page(request, "item.html", ac, tab="upkeep", it=_item_or_404(ac, item_id), log=log)


@app.post("/a/{tail}/items")
def save_item(tail: str, id: str = Form(""), name: str = Form(...), category: str = Form("inspection"),
              reference: str = Form(""), required: str = Form(""), interval_months: str = Form(""),
              interval_days: str = Form(""), interval_hours: str = Form(""), meter: str = Form("tach"),
              end_of_month: str = Form(""), warn_days: str = Form("30"), warn_hours: str = Form("10"),
              last_done_date: str = Form(""), last_done_hours: str = Form(""), due_date_fixed: str = Form(""),
              due_hours_fixed: str = Form(""), notes: str = Form(""), active: str = Form("1")):
    ac = _aircraft_or_404(tail)
    if _i(id):
        _item_or_404(ac, _i(id))
    warn_d, warn_h = _i(warn_days), _f(warn_hours)
    undo_id = actions.save_item(conn(), ac["id"], dict(
        id=_i(id), name=name.strip(), category=category, reference=_s(reference),
        required=required if required in ("vfr", "ifr") else None,
        interval_months=_i(interval_months), interval_days=_i(interval_days), interval_hours=_f(interval_hours),
        meter=meter, end_of_month=1 if end_of_month else 0, warn_days=30 if warn_d is None else warn_d,
        warn_hours=10 if warn_h is None else warn_h, last_done_date=_s(last_done_date),
        last_done_hours=_f(last_done_hours), due_date_fixed=_s(due_date_fixed), due_hours_fixed=_f(due_hours_fixed),
        notes=_s(notes), active=1 if active == "1" else 0))
    return back(ac["tail"], f"/a/{ac['tail']}/items", saved=undo_id)


@app.post("/a/{tail}/items/{item_id}/signoff")
def sign_off(tail: str, item_id: int, done_date: str = Form(...), done_hours: str = Form(""),
             by_whom: str = Form(""), notes: str = Form(""), next_due_date: str = Form(""),
             next_due_hours: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    _item_or_404(ac, item_id)
    undo_id = actions.sign_off(conn(), item_id, _day(done_date), _f(done_hours), _s(by_whom), _s(notes),
                               _s(next_due_date), _f(next_due_hours))
    return back(ac["tail"], next, saved=undo_id)


@app.get("/a/{tail}/flights", response_class=HTMLResponse)
def flights_page(request: Request, tail: str, all: int = 0):
    ac = _aircraft_or_404(tail)
    rows = [dict(f) for f in db.flights(conn(), ac["id"], 5000)]
    months = []
    for f in rows:
        d = date.fromisoformat(f["date"])
        f["stops"], f["day"] = insights.stops(f), insights.day(d, date.today())
        if not months or months[-1]["key"] != f["date"][:7]:
            months.append({"key": f["date"][:7], "label": f"{d:%B %Y}", "flights": [], "hours": 0.0})
        months[-1]["flights"].append(f)
        months[-1]["hours"] += f["total_time"] or 0
    return page(request, "flights.html", ac, tab="flights", months=months if all else months[:6],
                more=not all and len(months) > 6, total=len(rows))


@app.post("/a/{tail}/flights")
def add_flight(tail: str, date_: str = Form(..., alias="date"), route_from: str = Form(""), route_to: str = Form(""),
               total_time: str = Form(""), hobbs_start: str = Form(""), hobbs_end: str = Form(""),
               tach_start: str = Form(""), tach_end: str = Form(""), oil_added_qt: str = Form(""),
               fuel_added_gal: str = Form(""), remarks: str = Form("")):
    ac = _aircraft_or_404(tail)
    undo_id = actions.add_flight(conn(), ac["id"], dict(
        date=_day(date_), route_from=_s(route_from), route_to=_s(route_to), total_time=_f(total_time),
        hobbs_start=_f(hobbs_start), hobbs_end=_f(hobbs_end), tach_start=_f(tach_start), tach_end=_f(tach_end),
        oil_added_qt=_f(oil_added_qt), fuel_added_gal=_f(fuel_added_gal), remarks=_s(remarks)))
    return back(ac["tail"], f"/a/{ac['tail']}/flights", saved=undo_id)


@app.post("/a/{tail}/flights/{fid}/delete")
def delete_flight(tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], f"/a/{ac['tail']}/flights", saved=actions.delete_flight(conn(), ac["id"], fid))


@app.get("/a/{tail}/vor", response_class=HTMLResponse)
def vor_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    checks = conn().execute("SELECT * FROM vor_checks WHERE aircraft_id = ? ORDER BY date DESC, id DESC", (ac["id"],)).fetchall()
    rows = [(c, due.vor_within_limits(c["method"], c["bearing_error"], c["bearing_error_2"])) for c in checks]
    return page(request, "vor.html", ac, tab="upkeep", rows=rows)


@app.post("/a/{tail}/vor")
def add_vor(tail: str, date_: str = Form(..., alias="date"), place: str = Form(""), method: str = Form(...),
            bearing_error: str = Form(""), bearing_error_2: str = Form(""), signed_by: str = Form(...),
            notes: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    if method not in due.VOR_MAX_ERROR:
        raise HTTPException(422, "Unknown VOR check method")
    undo_id, _ = actions.log_vor(conn(), ac["id"], _day(date_), method, signed_by.strip(), _f(bearing_error),
                                 _f(bearing_error_2), _s(place), _s(notes))
    return back(ac["tail"], next, saved=undo_id)


@app.get("/a/{tail}/oil", response_class=HTMLResponse)
def oil_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    events = sorted((e for e in db.oil_events(conn(), ac["id"]) if e["quarts"] or e["oil_change"]),
                    key=lambda e: (e["date"], e["hours"] or 0), reverse=True)
    for e in events:
        e["day"] = insights.day(date.fromisoformat(e["date"]), date.today())
    return page(request, "oil.html", ac, tab="oil", events=events[:40])


@app.post("/a/{tail}/oil")
def add_oil(tail: str, date_: str = Form(..., alias="date"), hours: str = Form(""), quarts: str = Form(...),
            oil_change: str = Form(""), notes: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    undo_id, _ = actions.add_oil(conn(), ac["id"], _day(date_), float(quarts), _f(hours), bool(oil_change), _s(notes))
    return back(ac["tail"], next, saved=undo_id)


@app.get("/a/{tail}/squawks", response_class=HTMLResponse)
def squawks_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    rows = conn().execute("SELECT * FROM squawks WHERE aircraft_id = ? AND closed IS NOT NULL ORDER BY opened DESC",
                          (ac["id"],)).fetchall()
    return page(request, "squawks.html", ac, tab="upkeep", rows=rows)


@app.post("/a/{tail}/squawks")
def add_squawk(tail: str, title: str = Form(...), opened: str = Form(""), detail: str = Form(""),
               grounding: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    undo_id, _ = actions.add_squawk(conn(), ac["id"], title.strip(), _s(detail), bool(grounding),
                                    _day(opened) if opened else None)
    return back(ac["tail"], next, saved=undo_id)


@app.post("/a/{tail}/squawks/{sid}/close")
def close_squawk(tail: str, sid: int, closed: str = Form(...), resolution: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], next, saved=actions.close_squawk(conn(), ac["id"], sid, _day(closed), _s(resolution)))


@app.post("/a/{tail}/undo/{undo_id}")
def undo(tail: str, undo_id: int, next: str = Form("")):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], next, undone=int(db.undo(conn(), undo_id)))


@app.get("/a/{tail}/import", response_class=HTMLResponse)
def import_page(request: Request, tail: str):
    return page(request, "import.html", _aircraft_or_404(tail), tab="flights", result=None, error=None)


@app.post("/a/{tail}/import", response_class=HTMLResponse)
async def import_csv(request: Request, tail: str, file: UploadFile = File(...)):
    ac = _aircraft_or_404(tail)
    text = (await file.read()).decode("utf-8", errors="replace")
    result = error = None
    try:
        result = db.import_flights(conn(), foreflight.parse_csv(text))
    except ValueError as e:
        error = str(e)
    return page(request, "import.html", ac, status=400 if error else 200, tab="flights", result=result, error=error)


# --- JSON API (for the scheduled ForeFlight sync, Home Assistant, burnplan) --

@app.get("/api/status")
def api_status():
    """Unauthenticated on purpose so a Home Assistant REST sensor on the LAN can read it."""
    out = {}
    for ac in db.all_aircraft(conn()):
        s = db.status_summary(conn(), ac["id"])
        out[ac["tail"]] = {
            "status": s["worst"],
            "vfr": {"status": s["vfr"].status, "text": s["vfr"].text},
            "ifr": {"status": s["ifr"].status, "text": s["ifr"].text},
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
