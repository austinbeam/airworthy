"""Maintenance logbook entries: search, links to what they back up, and importing a finished set."""
from __future__ import annotations

import io
import json
import re
import sqlite3
import zipfile
from datetime import date

from . import breakdown, db, library

AD_NUMBER = re.compile(r"\b(?:19|20)?(\d{2})-(\d{2})-(\d{2})\b")
# Wording that names a standard item. Only used to suggest a link, never to change a due date.
HINTS = [
    ("annual", r"annual inspection"), ("oil change", r"oil change|(chang|replac)\w* (the )?(engine )?oil(?! (cooler|press|pump|temp|suc))|oil (and|\+|&) filter|drained (the )?(engine )?oil"),
    ("elt inspection", r"91\.207\s*\(?d|elt (was )?(inspect|test|check)"), ("elt battery", r"elt batter"),
    ("transponder", r"91\.413|transponder (test|check)"), ("pitot", r"91\.411|pitot[- /]static"),
    ("spark plug", r"spark plugs? .{0,20}(replac|new)|(replac|(?<!re-)(?<!re)install|chang)\w* .{0,20}(spark )?plugs\b"),
    ("magneto", r"\bmag(neto)?s?\b.{0,40}(500|overhaul|o/h|replac|inspect|removed|install)|(replac|remov|install)\w* .{0,25}\bmag(neto)?s?\b"), ("nose tire", r"nose (gear )?tire"), ("main tire", r"mains?\)? .{0,20}tires?"),
]


def ad_numbers(text: str) -> set[str]:
    """AD numbers in one form, so 1978-23-01 and 78-23-01 match."""
    return {"-".join(m) for m in AD_NUMBER.findall(text or "")}


SIDES = {"left": r"\b(left|l/?h)\b", "right": r"\b(right|r/?h)\b"}


def _side_fits(name: str, text: str) -> bool:
    """False if the item is for one side and the entry only names the other."""
    side = next((s for s in SIDES if re.search(rf"\b{s}\b", name)), None)
    other = {"left": "right", "right": "left"}.get(side)
    return not side or bool(re.search(SIDES[side], text)) or not re.search(SIDES[other], text)


def suggest(items: list, text: str) -> list[int]:
    """Items an entry seems to be about."""
    ads, low, out = ad_numbers(text), (text or "").lower(), []
    for it in items:
        if ads & ad_numbers(f"{it['name']} {it['reference'] or ''}"):
            out.append(it["id"])
        elif any(key in it["name"].lower() and re.search(pattern, low) for key, pattern in HINTS) and _side_fits(it["name"].lower(), low):
            out.append(it["id"])
    return out


def book_for(name: str) -> str:
    """Which logbook work on this item normally goes in."""
    low = name.lower()
    if re.search(r"oil|engine|mag|plug|tbo|injector|cylinder|exhaust|alternator", low):
        return "engine"
    if "prop" in low:
        return "propeller"
    return "avionics" if re.search(r"transponder|pitot|vor|nav|gps", low) else "airframe"


def link(conn, source: str, source_id: int, target: str, target_id: int) -> int | None:
    cur = conn.execute("INSERT OR IGNORE INTO links (source, source_id, target, target_id) VALUES (?,?,?,?)",
                       (source, source_id, target, target_id))
    return cur.lastrowid if cur.rowcount else None


def set_links(conn, entry_id: int, target: str, ids: list[int]) -> None:
    conn.execute("DELETE FROM links WHERE source = 'entry' AND source_id = ? AND target = ?", (entry_id, target))
    for i in ids:
        link(conn, "entry", entry_id, target, i)


def save_entry(conn, aircraft_id: int, fields: dict, entry_id: int | None = None) -> int:
    cols = ["book", "date", "tach", "total_time", "text", "signed_by", "check_note", "file_id", "page", *breakdown.FIELDS]
    vals = [fields.get(c) for c in cols]
    if entry_id:
        conn.execute(f"UPDATE log_entries SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ? AND aircraft_id = ?",
                     [*vals, entry_id, aircraft_id])
        return entry_id
    return conn.execute(f"INSERT INTO log_entries (aircraft_id, {', '.join(cols)}) VALUES ({','.join('?' * (len(cols) + 1))})",
                        [aircraft_id, *vals]).lastrowid


def set_breakdown(conn, entry_id: int, cleaned: dict) -> None:
    conn.execute(f"UPDATE log_entries SET {', '.join(c + ' = ?' for c in breakdown.FIELDS)} WHERE id = ?",
                 [*(cleaned[c] for c in breakdown.FIELDS), entry_id])


def search(conn, aircraft_id: int, words: str = "", book: str = "", limit: int = 100, system: str = "") -> list[dict]:
    """Entries containing every word, newest first."""
    sql, args = "SELECT * FROM log_entries WHERE aircraft_id = ?", [aircraft_id]
    if book:
        sql, args = sql + " AND book = ?", [*args, book]
    if system:
        sql, args = sql + " AND system = ?", [*args, system]
    for w in words.split():
        like = "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        places = [f"IFNULL({c},'') LIKE ? ESCAPE '\\'" for c in ("text", "signed_by", "date", "title", "summary")]
        places.append("EXISTS (SELECT 1 FROM json_tree(log_entries.details) WHERE atom LIKE ? ESCAPE '\\')")
        sql += f" AND ({' OR '.join(places)})"
        args += [like] * len(places)
    return with_links(conn, conn.execute(sql + " ORDER BY date IS NULL, date DESC, id DESC LIMIT ?", [*args, limit]))


def with_links(conn, rows) -> list[dict]:
    out = []
    for r in rows:
        e = dict(r)
        e["parsed"] = breakdown.view(e)
        e["items"] = conn.execute("SELECT i.* FROM links l JOIN items i ON i.id = l.target_id "
                                  "WHERE l.source = 'entry' AND l.source_id = ? AND l.target = 'item'", (e["id"],)).fetchall()
        e["squawks"] = conn.execute("SELECT q.* FROM links l JOIN squawks q ON q.id = l.target_id "
                                    "WHERE l.source = 'entry' AND l.source_id = ? AND l.target = 'squawk'", (e["id"],)).fetchall()
        out.append(e)
    return out


def entries_for(conn, target: str, target_id: int) -> list[dict]:
    return with_links(conn, conn.execute(
        "SELECT e.* FROM links l JOIN log_entries e ON e.id = l.source_id WHERE l.source = 'entry' AND l.target = ? "
        "AND l.target_id = ? ORDER BY e.date DESC, e.id DESC", (target, target_id)))


def files_for(conn, target: str, target_id: int) -> list:
    return conn.execute("SELECT f.* FROM links l JOIN files f ON f.id = l.source_id WHERE l.source = 'file' AND l.target = ? "
                        "AND l.target_id = ? ORDER BY f.id DESC", (target, target_id)).fetchall()


def proof(conn, aircraft_id: int) -> dict[int, int]:
    """For each item, the entry that backs its last sign-off: that day or later, or within an hour on the tach."""
    rows = conn.execute("SELECT i.id AS item, e.id AS entry FROM items i JOIN links l ON l.target = 'item' AND l.target_id = i.id "
                        "AND l.source = 'entry' JOIN log_entries e ON e.id = l.source_id "
                        "WHERE i.aircraft_id = ? AND (e.date >= i.last_done_date OR (i.last_done_date IS NULL AND i.meter = 'tach' "
                        "AND ABS(e.tach - i.last_done_hours) <= 1)) ORDER BY e.date DESC", (aircraft_id,))
    return {r["item"]: r["entry"] for r in rows}


def unread(conn, aircraft_id: int) -> list[tuple]:
    """(file, [page numbers]) for logbook pages nobody has typed in yet."""
    out = []
    for f in conn.execute("SELECT * FROM files WHERE aircraft_id = ? AND kind = 'logbook' ORDER BY id", (aircraft_id,)):
        done = {r["page"] for r in conn.execute("SELECT page FROM pages_read WHERE file_id = ?", (f["id"],))}
        done |= {r["page"] for r in conn.execute("SELECT DISTINCT page FROM log_entries WHERE file_id = ?", (f["id"],))}
        left = [p for p in range(1, f["pages"] + 1) if p not in done]
        if left:
            out.append((f, left))
    return out


def mark_read(conn, file_id: int, page: int, done: bool = True) -> None:
    conn.execute("INSERT OR IGNORE INTO pages_read (file_id, page) VALUES (?, ?)" if done else
                 "DELETE FROM pages_read WHERE file_id = ? AND page = ?", (file_id, page))


def _day(v):
    return date.fromisoformat(v).isoformat() if v else None


def import_bundle(conn, aircraft_id: int, stream) -> dict:
    """Load a zip holding logbook.json and the scans it names. Loading it twice adds nothing, except a breakdown for
    entries that have none yet.

    logbook.json: {"files": [{"path", "title", "kind", "book", "read_pages": [..]}],
                   "entries": [{"file": <path>, "page", "book", "date", "tach", "total_time", "text",
                                "signed_by", "check_note", "items": [<item name>], "title", "summary", "system", "hobbs",
                                "work": [{"head", "text"}], "parts": [{"name", "pn", "sn"}], "tests": [{"label", "value"}]}],
                   "ads": [{"number", "title", "status", "note", "effective", "file", "page"}],
                   "details": {"make_model", "serial", "engine", "propeller"},
                   "clocks": [{"component", "total", "meter", "reading", "basis"}],
                   "sign_offs": [{"item", "date", "hours", "by", "notes"}]}
    Details and clocks only fill in what's blank, and a sign-off only counts for an item with no date or hours yet.
    """
    counts = {"files": 0, "entries": 0, "links": 0, "ads": 0, "already_here": 0, "broken_down": 0, "sign_offs": 0}
    try:
        z = zipfile.ZipFile(stream)
        data = json.loads(z.read("logbook.json"))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise ValueError("That zip doesn't contain a logbook.json file.")
    from . import advisories
    items = conn.execute("SELECT * FROM items WHERE aircraft_id = ?", (aircraft_id,)).fetchall()
    by_name = {i["name"].lower(): i["id"] for i in items}
    ids, old_files, wordings = {}, set(), {e.get("text") for e in data.get("entries", [])}
    try:
        for f in data.get("files", []):
            fid, new = library.add(conn, aircraft_id, [io.BytesIO(z.read(f["path"]))], f.get("title") or f["path"],
                                   f.get("kind", "logbook"), f.get("book"))
            ids[f["path"]] = fid
            if not new:
                old_files.add(fid)
            counts["files"] += new
            for p in f.get("read_pages", []):
                mark_read(conn, fid, int(p))
        for e in data.get("entries", []):
            fields = {**e, **breakdown.clean(e), "file_id": ids.get(e.get("file")), "date": _day(e.get("date"))}
            fields["book"] = e.get("book") if e.get("book") in library.BOOKS else "airframe"
            here = conn.execute("SELECT id, title, details FROM log_entries WHERE aircraft_id = ? AND date IS ? AND text = ? AND file_id IS ? AND page IS ?",
                            (aircraft_id, fields["date"], e["text"], fields["file_id"], e.get("page"))).fetchone()
            if here is None and fields["file_id"] in old_files:
                # Someone may have corrected the wording since. The same page and day, with wording this file doesn't have, is that entry.
                here = next((r for r in conn.execute("SELECT id, title, details, text FROM log_entries WHERE aircraft_id = ? AND file_id = ? "
                                                     "AND page IS ? AND date IS ? ORDER BY id",
                                                     (aircraft_id, fields["file_id"], e.get("page"), fields["date"]))
                             if r["text"] not in wordings), None)
            if here:
                counts["already_here"] += 1
                if fields["title"] and not here["title"] and not here["details"]:
                    counts["broken_down"] += 1
                    set_breakdown(conn, here["id"], fields)
                continue
            eid = save_entry(conn, aircraft_id, fields)
            counts["entries"] += 1
            named = [by_name[n.lower()] for n in e["items"] if n.lower() in by_name] if "items" in e else suggest(items, e["text"])
            counts["links"] += sum(link(conn, "entry", eid, "item", i) is not None for i in named)
        for a in data.get("ads", []):
            counts["ads"] += advisories.record(conn, aircraft_id, a["number"], a["title"], a["status"], a.get("note"),
                                               _day(a.get("effective")), ids.get(a.get("file")), a.get("page"))
        for col in ("make_model", "serial", "engine", "propeller"):
            if (data.get("details") or {}).get(col):
                conn.execute(f"UPDATE aircraft SET {col} = ? WHERE id = ? AND COALESCE({col}, '') = ''", (data["details"][col], aircraft_id))
        have = db.clocks(conn, aircraft_id)
        for c in data.get("clocks", []):
            if c["component"] not in have:
                db.set_clock(conn, aircraft_id, c["component"], float(c["total"]), c.get("meter", "tach"), float(c["reading"]), c.get("basis"))
        for d in data.get("sign_offs", []):
            it = next((i for i in items if i["name"].lower() == d["item"].lower()), None)
            if it and it["last_done_date"] is None and it["last_done_hours"] is None:
                db.sign_off_item(conn, it["id"], _day(d["date"]), d.get("hours"), d.get("by"), d.get("notes"))
                counts["sign_offs"] += 1
        conn.commit()
    except (KeyError, TypeError, ValueError, sqlite3.Error) as err:
        conn.rollback()
        raise ValueError(f"The logbook file has a problem: {err}")
    return counts
