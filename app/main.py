from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime
from itertools import zip_longest
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.datastructures import FormData

from . import actions, advisories, backup, breakdown, costs, db, due, foreflight, insights, library, logbook, mcp_server, notify, plans

APP_NAME = os.environ.get("APP_NAME", "airworthy")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.globals["APP_NAME"] = APP_NAME
templates.env.globals["THEME_DOMAIN"] = os.environ.get("THEME_DOMAIN", "")  # shares the light/dark choice with other apps there
# Browsers keep the stylesheet and script until an update changes them.
templates.env.globals["ASSET_VERSION"] = int(max(f.stat().st_mtime for f in (HERE / "static").glob("*.*")))
templates.env.globals["show"] = lambda d: insights.day(date.fromisoformat(d) if isinstance(d, str) else d, date.today())
templates.env.globals["full"] = lambda d: insights.day(date.fromisoformat(d) if isinstance(d, str) else d, date.min)
templates.env.globals["SYSTEMS"] = breakdown.SYSTEMS
templates.env.globals["month"] = lambda d: insights.month(d, date.today())

conn = db.current


def _notify():
    with db.scope():
        notify.run_daily(conn())


async def _notifier_loop():
    hour = int(os.environ.get("NOTIFY_HOUR", "7"))
    while True:
        if datetime.now().hour >= hour:
            await asyncio.to_thread(_notify)
        await asyncio.sleep(1800)


def housekeeping():
    """Nightly backup, and a weekly look for new ADs. Each failure is kept so the pages can show it."""
    c = db.connect()  # its own connection: this runs beside page requests
    try:
        def attempt(name, job):
            try:
                job()
                db.set_setting(c, f"{name}_error", "")
            except Exception as e:
                logging.exception("%s failed", name)
                c.rollback()
                db.set_setting(c, f"{name}_error", f"{date.today().isoformat()}: {e}")
        attempt("backup", lambda: backup.run(c))
        for ac in db.all_aircraft(c):
            last = advisories.last_check(c, ac)
            if advisories.terms(ac) and (last is None or (date.today() - date.fromisoformat(last)).days >= 7):
                attempt("ad_watch", lambda: advisories.check(c, ac))
    finally:
        c.close()


async def _housekeeping_loop():
    while True:
        try:
            await asyncio.to_thread(housekeeping)
        except Exception:
            logging.exception("housekeeping failed")
        await asyncio.sleep(6 * 3600)


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(_notifier_loop()) if os.environ.get("NOTIFY_DISABLED") != "1" else None
    chores = asyncio.create_task(_housekeeping_loop()) if os.environ.get("HOUSEKEEPING_DISABLED") != "1" else None
    # A fresh MCP app (and session manager) per startup: its manager can only run once.
    _mcp_auth.inner = mcp_server.http_app(_allowed)
    async with mcp_server.mcp.session_manager.run():
        yield
    for t in (task, chores):
        if t:
            t.cancel()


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
            and not path.startswith(("/mcp/", "/api/foreflight/", "/calendar/")):
        return JSONResponse({"error": "not available on this address"}, 404)
    # Browsers label requests that another website triggered; none of those should change anything here.
    if request.method == "POST" and path.startswith(("/a/", "/aircraft", "/burnplan")) \
            and request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"error": "cross-site request refused"}, 403)
    return await call_next(request)


class OwnConnection:
    """Gives each request its own database connection."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(("/static/", "/mcp")):  # the MCP tools open their own
            return await self.app(scope, receive, send)
        with db.scope():
            await self.app(scope, receive, send)


app.add_middleware(OwnConnection)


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
        "nav_cycles": [due.nav_cycle(date.today(), n) for n in (0, 1, -1)],
        "signer": signer["signed_by"] if signer else "", "vor_limits": due.VOR_MAX_ERROR,
        "new_ads": conn().execute("SELECT COUNT(*) FROM ad_notices WHERE aircraft_id = ? AND status = 'new'", (ac["id"],)).fetchone()[0],
        "backup_error": db.get_setting(conn(), "backup_error"),
        "vor_labels": VOR_LABELS, "books": library.BOOKS, "proof": logbook.proof(conn(), ac["id"]), **ctx}, status_code=status)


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
                visit=insights.shop_visit(s["views"], date.today()), gone=len(db.gone_flights(conn(), ac["id"])), planned=plans.upcoming(conn(), ac)[:3])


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
    return page(request, "item.html", _aircraft_or_404(tail), tab="upkeep", it=None, log=[], entries=[], files=[], choices=[])


@app.get("/a/{tail}/items/{item_id}", response_class=HTMLResponse)
def item_page(request: Request, tail: str, item_id: int):
    ac = _aircraft_or_404(tail)
    log = conn().execute("SELECT * FROM item_log WHERE item_id = ? ORDER BY done_date DESC, id DESC", (item_id,)).fetchall()
    entries = logbook.entries_for(conn(), "item", item_id)
    linked = {e["id"] for e in entries}
    return page(request, "item.html", ac, tab="upkeep", it=_item_or_404(ac, item_id), log=log, entries=entries,
                files=logbook.files_for(conn(), "item", item_id),
                choices=[e for e in logbook.search(conn(), ac["id"], limit=300) if e["id"] not in linked])


@app.post("/a/{tail}/items")
def save_item(tail: str, id: str = Form(""), name: str = Form(...), category: str = Form("inspection"),
              reference: str = Form(""), required: str = Form(""), interval_months: str = Form(""),
              interval_days: str = Form(""), interval_hours: str = Form(""),
              schedule: str = Form(""), meter: str = Form("tach"),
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
        schedule="nav" if schedule == "nav" else None, meter=meter, end_of_month=1 if end_of_month else 0, warn_days=30 if warn_d is None else warn_d,
        warn_hours=10 if warn_h is None else warn_h, last_done_date=_s(last_done_date),
        last_done_hours=_f(last_done_hours), due_date_fixed=_s(due_date_fixed), due_hours_fixed=_f(due_hours_fixed),
        notes=_s(notes), active=1 if active == "1" else 0))
    return back(ac["tail"], f"/a/{ac['tail']}/items", saved=undo_id)


@app.post("/a/{tail}/items/{item_id}/signoff")
def sign_off(tail: str, item_id: int, done_date: str = Form(...), done_hours: str = Form(""),
             by_whom: str = Form(""), notes: str = Form(""), next_due_date: str = Form(""),
             next_due_hours: str = Form(""), cycle_expires: str = Form(""), next: str = Form(""), photo: list[UploadFile] = File([])):
    ac = _aircraft_or_404(tail)
    if _item_or_404(ac, item_id)["schedule"] == "nav":
        next_due_date = _day(cycle_expires) if cycle_expires else ""
    streams = _streams(photo)
    undo_id = actions.sign_off(conn(), item_id, _day(done_date), _f(done_hours), _s(by_whom), _s(notes),
                               _s(next_due_date), _f(next_due_hours), streams)
    return back(ac["tail"], next, saved=undo_id)


@app.get("/a/{tail}/flights", response_class=HTMLResponse)
def flights_page(request: Request, tail: str):
    """Planned flights, which ForeFlight calls Flights. They never count toward hours."""
    ac = _aircraft_or_404(tail)
    return page(request, "flights.html", ac, tab="more", planned=plans.upcoming(conn(), ac), synced=db.get_setting(conn(), "foreflight_synced"))


@app.get("/a/{tail}/flight-log", response_class=HTMLResponse)
def flight_log_page(request: Request, tail: str, all: int = 0, pilot: int | None = None):
    """Flown flights, from the ForeFlight logbook."""
    ac = _aircraft_or_404(tail)
    rows = [dict(f) for f in db.flights(conn(), ac["id"], 5000, pilot)]
    months = []
    for f in rows:
        d = date.fromisoformat(f["date"])
        f["stops"], f["day"] = insights.stops(f), insights.day(d, date.today())
        if not months or months[-1]["key"] != f["date"][:7]:
            months.append({"key": f["date"][:7], "label": f"{d:%B %Y}", "flights": [], "hours": 0.0})
        months[-1]["flights"].append(f)
        months[-1]["hours"] += f["total_time"] or 0
    return page(request, "flight_log.html", ac, tab="more", gone=[] if pilot is not None else db.gone_flights(conn(), ac["id"]), months=months if all else months[:6],
                more=not all and len(months) > 6, total=len(rows), pilots=db.pilots(conn(), ac["id"]), pilot=pilot, hours=sum(f["total_time"] or 0 for f in rows),
                unknown=conn().execute("SELECT COUNT(*) FROM flights WHERE aircraft_id = ? AND pilot_id IS NULL", (ac["id"],)).fetchone()[0],
                synced=db.get_setting(conn(), "foreflight_synced"),
                waiting=conn().execute("SELECT * FROM burns WHERE aircraft_id = ? AND flight_id IS NULL ORDER BY date DESC", (ac["id"],)).fetchall())


@app.post("/a/{tail}/meters")
def log_meters(tail: str, date_: str = Form(..., alias="date"), tach: str = Form(""), hobbs: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    undo_id, _ = actions.log_meters(conn(), ac["id"], _day(date_), _f(tach), _f(hobbs))
    return back(ac["tail"], next, saved=undo_id)


@app.post("/a/{tail}/flight-log")
def add_flight(tail: str, date_: str = Form(..., alias="date"), route_from: str = Form(""), route_to: str = Form(""),
               total_time: str = Form(""), hobbs_start: str = Form(""), hobbs_end: str = Form(""),
               tach_start: str = Form(""), tach_end: str = Form(""), oil_added_qt: str = Form(""),
               fuel_added_gal: str = Form(""), pilot: str = Form(""), remarks: str = Form("")):
    ac = _aircraft_or_404(tail)
    undo_id = actions.add_flight(conn(), ac["id"], dict(
        date=_day(date_), route_from=_s(route_from), route_to=_s(route_to), total_time=_f(total_time),
        hobbs_start=_f(hobbs_start), hobbs_end=_f(hobbs_end), tach_start=_f(tach_start), tach_end=_f(tach_end),
        oil_added_qt=_f(oil_added_qt), fuel_added_gal=_f(fuel_added_gal), pilot=_s(pilot), remarks=_s(remarks)))
    return back(ac["tail"], f"/a/{ac['tail']}/flight-log", saved=undo_id)


@app.post("/a/{tail}/flight-log/{fid}/pilot")
def set_pilot(tail: str, fid: int, pilot: str = Form(...), showing: int | None = Form(None)):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], f"/a/{ac['tail']}/flight-log", saved=actions.set_pilot(conn(), ac["id"], fid, pilot), pilot=showing)


@app.post("/a/{tail}/pilots/default")
def default_pilot(tail: str, name: str = Form(...)):
    ac = _aircraft_or_404(tail)
    db.set_default_pilot(conn(), name)
    return RedirectResponse(f"/a/{ac['tail']}/flight-log#pilots", 303)


@app.post("/a/{tail}/pilots/{pid}")
def rename_pilot(tail: str, pid: int, name: str = Form(...)):
    ac = _aircraft_or_404(tail)
    db.rename_pilot(conn(), pid, name)
    return RedirectResponse(f"/a/{ac['tail']}/flight-log#pilots", 303)


@app.post("/a/{tail}/flight-log/{fid}/delete")
def delete_flight(tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], f"/a/{ac['tail']}/flight-log", saved=actions.delete_flight(conn(), ac["id"], fid))


@app.post("/a/{tail}/flight-log/{fid}/keep")
def keep_flight(tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], f"/a/{ac['tail']}/flight-log", saved=actions.keep_flight(conn(), ac["id"], fid))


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
    return page(request, "oil.html", ac, tab="more", events=events[:40])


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
    ids = [q["id"] for q in rows] + [q["id"] for q in db.status_summary(conn(), ac["id"])["squawks"]]
    return page(request, "squawks.html", ac, tab="more", rows=rows,
                files={i: logbook.files_for(conn(), "squawk", i) for i in ids},
                entries={i: logbook.entries_for(conn(), "squawk", i) for i in ids})


@app.post("/a/{tail}/squawks")
def add_squawk(tail: str, title: str = Form(...), opened: str = Form(""), detail: str = Form(""),
               grounding: str = Form(""), next: str = Form(""), photo: list[UploadFile] = File([])):
    ac = _aircraft_or_404(tail)
    undo_id, _ = actions.add_squawk(conn(), ac["id"], title.strip(), _s(detail), bool(grounding),
                                    _day(opened) if opened else None, _streams(photo))
    return back(ac["tail"], next, saved=undo_id)


@app.post("/a/{tail}/squawks/{sid}/close")
def close_squawk(tail: str, sid: int, closed: str = Form(...), resolution: str = Form(""), next: str = Form("")):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], next, saved=actions.close_squawk(conn(), ac["id"], sid, _day(closed), _s(resolution)))


def _streams(uploads) -> list:
    """The files someone actually chose; browsers send one empty upload when none was."""
    return [u.file for u in uploads if u.filename]


@app.exception_handler(ValueError)
async def bad_value(request: Request, e: ValueError):
    """Say plainly what was wrong with a form or file, and drop anything half-saved."""
    conn().rollback()
    if request.url.path.startswith("/a/"):
        return templates.TemplateResponse(request, "problem.html", {"message": str(e)}, status_code=400)
    return JSONResponse({"error": str(e)}, 400)


# --- logbook ---------------------------------------------------------------

@app.get("/a/{tail}/logbook", response_class=HTMLResponse)
def logbook_page(request: Request, tail: str, q: str = "", book: str = "", system: str = "", all: int = 0):
    ac = _aircraft_or_404(tail)
    book = book if book in library.BOOKS else ""
    system = system if system in breakdown.SYSTEMS else ""
    entries = logbook.search(conn(), ac["id"], q, book, 5000 if all else 41, system)
    waiting = {f["id"]: len(pages) for f, pages in logbook.unread(conn(), ac["id"])}
    files = conn().execute("SELECT * FROM files WHERE aircraft_id = ? ORDER BY kind DESC, id", (ac["id"],)).fetchall()
    checks = conn().execute("SELECT * FROM log_entries WHERE aircraft_id = ? AND check_note IS NOT NULL ORDER BY date",
                            (ac["id"],)).fetchall()
    return page(request, "logbook.html", ac, tab="logbook", entries=entries if all else entries[:40],
                more=not all and len(entries) > 40, q=q, book=book, system=system, files=files, waiting=waiting, checks=checks)


@app.post("/a/{tail}/files")
def upload(tail: str, file: list[UploadFile] = File(...), title: str = Form(""), kind: str = Form("logbook"), book: str = Form("airframe")):
    ac = _aircraft_or_404(tail)
    chosen = [u for u in file if u.filename]
    if not chosen:
        raise ValueError("Choose a file first.")
    if len(chosen) == 1 and chosen[0].filename.lower().endswith(".zip"):
        n = logbook.import_bundle(conn(), ac["id"], chosen[0].file)
        return RedirectResponse(f"/a/{ac['tail']}/logbook?loaded={n['entries']}", 303)
    name = title.strip() or chosen[0].filename.rsplit(".", 1)[0]
    undo_id, fid = actions.add_file(conn(), ac["id"], [u.file for u in chosen], name, kind, book)
    return back(ac["tail"], f"/a/{ac['tail']}/files/{fid}", saved=undo_id)


def _file_or_404(ac, fid: int):
    f = conn().execute("SELECT * FROM files WHERE id = ? AND aircraft_id = ?", (fid, ac["id"])).fetchone()
    if f is None:
        raise HTTPException(404, "No such file")
    return f


@app.get("/a/{tail}/files/{fid}", response_class=HTMLResponse)
def file_page(request: Request, tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    f = _file_or_404(ac, fid)
    counts = {r["page"]: r["n"] for r in conn().execute(
        "SELECT page, COUNT(*) AS n FROM log_entries WHERE file_id = ? GROUP BY page", (fid,))}
    done = {r["page"] for r in conn().execute("SELECT page FROM pages_read WHERE file_id = ?", (fid,))}
    return page(request, "file.html", ac, tab="logbook", f=f, counts=counts, done=done)


@app.post("/a/{tail}/files/{fid}")
def edit_file(tail: str, fid: int, title: str = Form(...), kind: str = Form("logbook"), book: str = Form("")):
    ac = _aircraft_or_404(tail)
    _file_or_404(ac, fid)
    return back(ac["tail"], f"/a/{ac['tail']}/files/{fid}", saved=actions.edit_file(conn(), fid, title.strip(), kind, book))


@app.post("/a/{tail}/files/{fid}/delete")
def delete_file(tail: str, fid: int):
    ac = _aircraft_or_404(tail)
    _file_or_404(ac, fid)
    return back(ac["tail"], f"/a/{ac['tail']}/logbook", saved=actions.delete_file(conn(), fid))


@app.get("/a/{tail}/files/{fid}/original")
def original(tail: str, fid: int):
    f = _file_or_404(_aircraft_or_404(tail), fid)
    return FileResponse(library.path_of(f), media_type=f["mime"], filename=f["title"].replace("/", "-") + library.EXT[f["mime"]],
                        content_disposition_type="inline", headers={"X-Content-Type-Options": "nosniff"})


@app.get("/a/{tail}/files/{fid}/{n}.jpg")
def page_jpg(tail: str, fid: int, n: int, w: int = 1600):
    f = _file_or_404(_aircraft_or_404(tail), fid)
    if w not in (360, 1600, 2600):
        raise HTTPException(404, "No such size")
    return FileResponse(library.page_image(f, n, w), media_type="image/jpeg", headers={"Cache-Control": "max-age=31536000, immutable"})


@app.get("/a/{tail}/files/{fid}/{n}", response_class=HTMLResponse)
def scan_page(request: Request, tail: str, fid: int, n: int, entry: int = 0):
    ac = _aircraft_or_404(tail)
    f = _file_or_404(ac, fid)
    if not 1 <= n <= f["pages"]:
        raise HTTPException(404, "No such page")
    rows = logbook.with_links(conn(), conn().execute("SELECT * FROM log_entries WHERE file_id = ? AND page = ? ORDER BY date, id", (fid, n)))
    ads = conn().execute("SELECT * FROM ad_notices WHERE file_id = ? AND page = ? ORDER BY id", (fid, n)).fetchall()
    done = conn().execute("SELECT 1 FROM pages_read WHERE file_id = ? AND page = ?", (fid, n)).fetchone()
    return page(request, "scan.html", ac, tab="logbook", f=f, n=n, rows=rows, ads=ads, done=bool(done), entry=entry)


@app.post("/a/{tail}/files/{fid}/{n}/read")
def set_read(tail: str, fid: int, n: int, done: str = Form("")):
    ac = _aircraft_or_404(tail)
    _file_or_404(ac, fid)
    logbook.mark_read(conn(), fid, n, bool(done))
    conn().commit()
    return back(ac["tail"], f"/a/{ac['tail']}/files/{fid}/{n}")


def _entry_or_404(ac, eid: int):
    e = conn().execute("SELECT * FROM log_entries WHERE id = ? AND aircraft_id = ?", (eid, ac["id"])).fetchone()
    if e is None:
        raise HTTPException(404, "No such entry")
    return e


@app.get("/a/{tail}/entries/new", response_class=HTMLResponse)
def new_entry(request: Request, tail: str, file: int = 0, n: int = 1):
    ac = _aircraft_or_404(tail)
    f = _file_or_404(ac, file) if file else None
    return page(request, "entry.html", ac, tab="logbook", e=None, f=f, n=n, linked=[], newer=[], squawks=_all_squawks(ac), squawk_ids=[])


def _all_squawks(ac):
    return conn().execute("SELECT * FROM squawks WHERE aircraft_id = ? ORDER BY opened DESC", (ac["id"],)).fetchall()


@app.get("/a/{tail}/entries/{eid}", response_class=HTMLResponse)
def entry_page(request: Request, tail: str, eid: int):
    ac = _aircraft_or_404(tail)
    e = logbook.with_links(conn(), [_entry_or_404(ac, eid)])[0]
    f = _file_or_404(ac, e["file_id"]) if e["file_id"] else None
    newer = [i for i in e["items"] if e["date"] and (not i["last_done_date"] or i["last_done_date"] < e["date"])]
    return page(request, "entry.html", ac, tab="logbook", e=e, f=f, n=e["page"], linked=[i["id"] for i in e["items"]],
                newer=newer, squawks=_all_squawks(ac), squawk_ids=[q["id"] for q in e["squawks"]])


async def _form(request: Request) -> FormData:
    return await request.form()


@app.post("/a/{tail}/entries")
def save_entry(tail: str, form: FormData = Depends(_form), id: str = Form(""), book: str = Form("airframe"), date_: str = Form("", alias="date"), tach: str = Form(""),
               total_time: str = Form(""), text: str = Form(...), signed_by: str = Form(""), check_note: str = Form(""),
               file_id: str = Form(""), page_: str = Form("", alias="page"), items: list[int] = Form([]), squawks: list[int] = Form([]),
               links_shown: str = Form(""), title: str = Form(""), summary: str = Form(""), system: str = Form(""), hobbs: str = Form("")):
    ac = _aircraft_or_404(tail)
    if _i(id):
        _entry_or_404(ac, _i(id))
    if _i(file_id):
        _file_or_404(ac, _i(file_id))
    for i in items:
        _item_or_404(ac, i)
    mine = {q["id"] for q in _all_squawks(ac)}
    fields = dict(book=book if book in library.BOOKS else "airframe", date=_day(date_) if date_ else None, tach=_f(tach),
                  total_time=_f(total_time), text=text.strip(), signed_by=_s(signed_by), check_note=_s(check_note),
                  file_id=_i(file_id), page=_i(page_))
    # Each group is a set of rows, sent as one list per column.
    groups = {g: [dict(zip(keys, row)) for row in zip_longest(*(form.getlist(f"{g}_{k}") for k in keys), fillvalue="")]
              for g, keys in breakdown.KEYS.items()}
    fields |= breakdown.clean(dict(title=title, summary=summary, system=system, hobbs=hobbs, **groups))
    undo_id, eid = actions.save_entry(conn(), ac["id"], fields, _i(id), items if links_shown else None,
                                      [q for q in squawks if q in mine])
    return back(ac["tail"], f"/a/{ac['tail']}/entries/{eid}", saved=undo_id)


@app.post("/a/{tail}/entries/{eid}/delete")
def delete_entry(tail: str, eid: int):
    ac = _aircraft_or_404(tail)
    _entry_or_404(ac, eid)
    return back(ac["tail"], f"/a/{ac['tail']}/logbook", saved=actions.delete_entry(conn(), eid))


@app.post("/a/{tail}/entries/{eid}/use/{item_id}")
def use_entry(tail: str, eid: int, item_id: int):
    """Sign an item off with what the logbook entry says."""
    ac = _aircraft_or_404(tail)
    e, it = _entry_or_404(ac, eid), _item_or_404(ac, item_id)
    if not e["date"]:
        raise ValueError("Add a date to the logbook entry first.")
    hours = e["tach"] if it["meter"] == "tach" else None
    if hours is None and it["interval_hours"]:
        raise ValueError(f"{it['name']} runs on hours, so the entry needs a {it['meter']} reading. Sign it off from Upkeep instead.")
    undo_id = actions.sign_off(conn(), item_id, e["date"], hours, e["signed_by"], None)
    return back(ac["tail"], f"/a/{ac['tail']}/entries/{eid}", saved=undo_id)


@app.post("/a/{tail}/items/{item_id}/link")
def link_entry(tail: str, item_id: int, entry: int = Form(...)):
    ac = _aircraft_or_404(tail)
    _item_or_404(ac, item_id)
    _entry_or_404(ac, entry)
    link_id = logbook.link(conn(), "entry", entry, "item", item_id)
    undo_id = db.record_undo(conn(), "Entry linked.", [db.added("links", link_id)]) if link_id else None
    return back(ac["tail"], f"/a/{ac['tail']}/items/{item_id}", saved=undo_id)


# --- everything else -------------------------------------------------------

@app.get("/a/{tail}/more", response_class=HTMLResponse)
def more_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    ads = advisories.notices(conn(), ac["id"])
    return page(request, "more.html", ac, tab="more", money=_costs(ac), new_ads=sum(n["status"] == "new" for n in ads),
                backup_day=backup.latest(), backup_error=db.get_setting(conn(), "backup_error"),
                next_flight=next(iter(plans.upcoming(conn(), ac)), None), last_flight=next(iter(db.flights(conn(), ac["id"], 1)), None))


def _costs(ac):
    rows = [dict(r) for r in conn().execute("SELECT * FROM expenses WHERE aircraft_id = ? ORDER BY date DESC, id DESC", (ac["id"],))]
    total = costs.summary(rows, [dict(f) for f in db.flights(conn(), ac["id"], 5000)], ac,
                          db.clocks(conn(), ac["id"]).get("engine"), date.today())
    return {**total, "rows": rows}


@app.get("/a/{tail}/costs", response_class=HTMLResponse)
def costs_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    m = _costs(ac)
    return page(request, "costs.html", ac, tab="more", money=m, categories=costs.CATEGORIES,
                files={r["id"]: logbook.files_for(conn(), "expense", r["id"]) for r in m["rows"]})


@app.post("/a/{tail}/costs")
def add_cost(tail: str, date_: str = Form(..., alias="date"), category: str = Form(...), amount: str = Form(...),
             vendor: str = Form(""), notes: str = Form(""), monthly: str = Form(""), photo: list[UploadFile] = File([])):
    ac = _aircraft_or_404(tail)
    if category not in costs.CATEGORIES:
        raise ValueError("Pick a category.")
    undo_id = actions.add_expense(conn(), ac["id"], _day(date_), category, _f(amount.replace("$", "").replace(",", "")),
                                  _s(vendor), _s(notes), bool(monthly), _streams(photo))
    return back(ac["tail"], f"/a/{ac['tail']}/costs", saved=undo_id)


@app.post("/a/{tail}/costs/{eid}/{what}")
def change_cost(tail: str, eid: int, what: str):
    ac = _aircraft_or_404(tail)
    return back(ac["tail"], f"/a/{ac['tail']}/costs", saved=actions.change_expense(conn(), ac["id"], eid, what))


@app.get("/a/{tail}/details", response_class=HTMLResponse)
def details_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    return page(request, "details.html", ac, tab="more", terms=advisories.terms(ac))


@app.post("/a/{tail}/details")
def save_details(tail: str, make_model: str = Form(""), serial: str = Form(""), engine: str = Form(""), propeller: str = Form(""),
                 home_base: str = Form(""), ad_terms: str = Form(""), overhaul_cost: str = Form(""), overhaul_hours: str = Form("")):
    ac = _aircraft_or_404(tail)
    terms = "\n".join(t.strip() for t in ad_terms.splitlines() if t.strip())
    if terms == "\n".join(advisories.terms({**dict(ac), "ad_terms": None})):
        terms = ""  # untouched, so keep following the model fields
    undo_id = actions.save_details(conn(), ac["id"], dict(
        make_model=_s(make_model), serial=_s(serial), engine=_s(engine), propeller=_s(propeller), home_base=_s(home_base),
        ad_terms=terms or None, overhaul_cost=_f(overhaul_cost.replace("$", "").replace(",", "")), overhaul_hours=_f(overhaul_hours)))
    return back(ac["tail"], f"/a/{ac['tail']}/details", saved=undo_id)


@app.post("/a/{tail}/clocks")
def save_clock(tail: str, component: str = Form(...), total: str = Form(...), meter: str = Form("tach"), reading: str = Form(...),
               basis: str = Form("")):
    ac = _aircraft_or_404(tail)
    if component not in ("airframe", "engine", "propeller") or meter not in ("tach", "hobbs"):
        raise ValueError("Pick a component and a meter.")
    if _f(total) is None or _f(reading) is None:
        raise ValueError("Enter both the total time and the meter reading.")
    undo_id = actions.set_clock(conn(), ac["id"], component, _f(total), meter, _f(reading), _s(basis))
    return back(ac["tail"], f"/a/{ac['tail']}/details", saved=undo_id)


@app.get("/a/{tail}/ads", response_class=HTMLResponse)
def ads_page(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    return page(request, "ads.html", ac, tab="more", ads=advisories.notices(conn(), ac["id"]), terms=advisories.terms(ac),
                checked=advisories.last_check(conn(), ac), labels=advisories.STATUSES, error=db.get_setting(conn(), "ad_watch_error"))


@app.post("/a/{tail}/ads/check")
def check_ads(tail: str):
    ac = _aircraft_or_404(tail)
    try:
        advisories.check(conn(), ac)
        db.set_setting(conn(), "ad_watch_error", "")
    except OSError as e:
        conn().rollback()
        db.set_setting(conn(), "ad_watch_error", f"{date.today().isoformat()}: {e}")
    conn().commit()
    return back(ac["tail"], f"/a/{ac['tail']}/ads")


@app.post("/a/{tail}/ads/{nid}")
def answer_ad(tail: str, nid: int, status: str = Form(...), note: str = Form("")):
    ac = _aircraft_or_404(tail)
    if status not in advisories.STATUSES:
        raise ValueError("Pick an answer.")
    undo_id, item_id = actions.answer_ad(conn(), ac["id"], nid, status, _s(note))
    where = f"/a/{ac['tail']}/items/{item_id}" if item_id else f"/a/{ac['tail']}/ads"
    return back(ac["tail"], where, saved=undo_id)


@app.get("/a/{tail}/packet", response_class=HTMLResponse)
def packet(request: Request, tail: str):
    ac = _aircraft_or_404(tail)
    entries = {i: e for i, e in logbook.proof(conn(), ac["id"]).items()}
    refs = {e: conn().execute("SELECT e.*, f.title AS file FROM log_entries e LEFT JOIN files f ON f.id = e.file_id WHERE e.id = ?",
                              (e,)).fetchone() for e in entries.values()}
    return page(request, "packet.html", ac, tab="more", entries=entries, refs=refs, ads=advisories.notices(conn(), ac["id"]),
                labels=advisories.STATUSES)


@app.get("/a/{tail}/backups", response_class=HTMLResponse)
def backups_page(request: Request, tail: str):
    return page(request, "backups.html", _aircraft_or_404(tail), tab="more", day=backup.latest(), separate=backup.separate(),
                where=backup.folder(), error=db.get_setting(conn(), "backup_error"))


@app.get("/a/{tail}/backups/download")
def download_backup(tail: str):
    _aircraft_or_404(tail)
    path = backup.zip_all(conn())
    return FileResponse(path, media_type="application/zip", filename=f"airworthy-{date.today().isoformat()}.zip",
                        background=BackgroundTask(path.unlink))


@app.post("/a/{tail}/undo/{undo_id}")
def undo(tail: str, undo_id: int, next: str = Form("")):
    ac = _aircraft_or_404(tail)
    done = int(db.undo(conn(), undo_id))
    # Undoing something new removes its own page, so go to the list it was on.
    m = re.fullmatch(r"/a/[^/]+/(entries|files|items)/(\d+)(/\d+)?", next)
    table = {"entries": "log_entries", "files": "files", "items": "items"}
    if m and conn().execute(f"SELECT 1 FROM {table[m[1]]} WHERE id = ?", (m[2],)).fetchone() is None:
        next = f"/a/{ac['tail']}/" + ("items" if m[1] == "items" else "logbook")
    return back(ac["tail"], next, undone=done)


@app.get("/a/{tail}/import", response_class=HTMLResponse)
def import_page(request: Request, tail: str):
    return page(request, "import.html", _aircraft_or_404(tail), tab="more", result=None, error=None)


@app.post("/a/{tail}/import", response_class=HTMLResponse)
async def import_csv(request: Request, tail: str, file: UploadFile = File(...)):
    ac = _aircraft_or_404(tail)
    text = (await file.read()).decode("utf-8", errors="replace")
    result = error = None
    try:
        result = db.import_flights(conn(), foreflight.parse_csv(text))
        plans.match_burns(conn())
    except ValueError as e:
        error = str(e)
    return page(request, "import.html", ac, status=400 if error else 200, tab="more", result=result, error=error)


# --- calendar and burnplan -------------------------------------------------

@app.get("/calendar/{name}")
def calendar_feed(name: str):
    """The feed a calendar app subscribes to. The secret in its address is the only key."""
    if not secrets.compare_digest(name.encode(), (plans.calendar_settings(conn())["secret"] + ".ics").encode()):
        raise HTTPException(404, "No such calendar")
    return Response(plans.feed(conn()), media_type="text/calendar; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/a/{tail}/calendar", response_class=HTMLResponse)
def calendar_page(request: Request, tail: str):
    choice = plans.calendar_settings(conn())
    base = f"https://{_allowed[0]}" if _allowed else str(request.base_url).rstrip("/")
    url = f"{base}/calendar/{choice['secret']}.ics"
    return page(request, "calendar.html", _aircraft_or_404(tail), tab="more", choice=choice, url=url, reachable=bool(_allowed),
                google="https://calendar.google.com/calendar/r?" + urlencode({"cid": "webcal://" + url.split("://", 1)[1]}),
                flights=plans.FLIGHTS, due_dates=plans.DUE_DATES)


@app.post("/a/{tail}/calendar")
def save_calendar(tail: str, flights: str = Form("mine"), due_: str = Form("required", alias="due"), new_address: str = Form("")):
    ac = _aircraft_or_404(tail)
    if flights not in plans.FLIGHTS or due_ not in plans.DUE_DATES:
        raise ValueError("Pick one of the choices.")
    db.set_setting(conn(), "calendar_flights", flights)
    db.set_setting(conn(), "calendar_due", due_)
    if new_address:
        db.set_setting(conn(), "calendar_secret", secrets.token_hex(20))
    return RedirectResponse(f"/a/{ac['tail']}/calendar", 303)


@app.get("/burnplan", response_class=HTMLResponse)
def burnplan_page(request: Request):
    """Opened by burnplan's Send button. The flights are after the # in the address, so the page's script reads them."""
    return templates.TemplateResponse(request, "burnplan.html", {"ac": None})


@app.post("/burnplan")
def save_burnplan(f: list[str] = Form(...)):
    burns = [plans.parse_burn(x) for x in f]
    n = plans.save_burns(conn(), burns)
    if not n["saved"]:
        raise ValueError("None of those flights are in an aircraft kept here.")
    tail = next(b["tail"] for b in burns if db.aircraft_by_tail(conn(), b["tail"]))
    return RedirectResponse(f"/a/{tail}/flight-log", 303)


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
    """Body: {"entries": [...]} as returned by the ForeFlight connector's list_logbook_entries.
    Add "complete_from": "2026-12-01" if that's every entry since then, to flag flights whose entry is gone."""
    entries = payload.get("entries") or []
    out = db.import_flights(conn(), foreflight.approved(entries))
    if payload.get("complete_from"):
        out["no_longer_in_foreflight"] = db.flag_gone(conn(), foreflight.listed(entries), payload["complete_from"])
    db.set_setting(conn(), "foreflight_synced", datetime.now().isoformat(timespec="minutes"))
    plans.match_burns(conn())
    return out


@app.post("/api/foreflight/planned", dependencies=[Depends(require_token)])
def api_foreflight_planned(payload: dict):
    """Body: {"flights": [...] as list_flights returns them, "complete_from": "2026-12-01T00:00:00Z"}."""
    return plans.save(conn(), [plans.from_connector(p) for p in payload.get("flights") or []], payload.get("complete_from"))


@app.post("/api/foreflight/csv", dependencies=[Depends(require_token)])
async def api_foreflight_csv(request: Request):
    text = (await request.body()).decode("utf-8", errors="replace")
    try:
        out = db.import_flights(conn(), foreflight.parse_csv(text))
        plans.match_burns(conn())
        return out
    except ValueError as e:
        return JSONResponse({"error": str(e)}, 400)


@app.post("/api/notify", dependencies=[Depends(require_token)])
def api_notify(force: bool = False):
    return notify.run_daily(conn(), force=force)
