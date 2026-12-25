"""Maintenance logbook entries: search, links to what they back up, and importing a finished set."""
from __future__ import annotations

import io
import json
import re
import sqlite3
import zipfile
from datetime import date

from . import db, library

AD_NUMBER = re.compile(r"\b(?:19|20)?(\d{2})-(\d{2})-(\d{2})\b")
# Wording that names a standard item. Only used to suggest a link, never to change a due date.
HINTS = [
    ("annual", r"annual inspection"), ("oil change", r"oil change|chang\w* (the )?(engine )?oil|oil (and|&) filter"),
    ("elt inspection", r"91\.207\s*\(?d|elt (was )?(inspect|test|check)"), ("elt battery", r"elt batter"),
    ("transponder", r"91\.413|transponder (test|check)"), ("pitot", r"91\.411|pitot[- /]static"),
    ("spark plug", r"spark plugs? .{0,20}(replac|new)|(replac|install|chang)\w* .{0,20}spark plugs?"),
    ("magneto", r"magneto.{0,40}(500|overhaul|inspect)"), ("nose tire", r"nose (gear )?tire"), ("main tire", r"mains? .{0,8}tires?"),
]


def ad_numbers(text: str) -> set[str]:
    """AD numbers in one form, so 1978-23-01 and 78-23-01 match."""
    return {"-".join(m) for m in AD_NUMBER.findall(text or "")}


def suggest(items: list, text: str) -> list[int]:
    """Items an entry seems to be about."""
    ads, low, out = ad_numbers(text), (text or "").lower(), []
    for it in items:
        if ads & ad_numbers(f"{it['name']} {it['reference'] or ''}"):
            out.append(it["id"])
        elif any(key in it["name"].lower() and re.search(pattern, low) for key, pattern in HINTS):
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
    cols = ["book", "date", "tach", "total_time", "text", "signed_by", "check_note", "file_id", "page"]
    vals = [fields.get(c) for c in cols]
    if entry_id:
        conn.execute(f"UPDATE log_entries SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ? AND aircraft_id = ?",
                     [*vals, entry_id, aircraft_id])
        return entry_id
    return conn.execute(f"INSERT INTO log_entries (aircraft_id, {', '.join(cols)}) VALUES ({','.join('?' * (len(cols) + 1))})",
                        [aircraft_id, *vals]).lastrowid


def search(conn, aircraft_id: int, words: str = "", book: str = "", limit: int = 100) -> list[dict]:
    """Entries containing every word, newest first."""
    sql, args = "SELECT * FROM log_entries WHERE aircraft_id = ?", [aircraft_id]
    if book:
        sql, args = sql + " AND book = ?", [*args, book]
    for w in words.split():
        like = "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql += " AND (text LIKE ? ESCAPE '\\' OR IFNULL(signed_by,'') LIKE ? ESCAPE '\\' OR IFNULL(date,'') LIKE ? ESCAPE '\\')"
        args += [like] * 3
    return with_links(conn, conn.execute(sql + " ORDER BY date IS NULL, date DESC, id DESC LIMIT ?", [*args, limit]))


def with_links(conn, rows) -> list[dict]:
    out = []
    for r in rows:
        e = dict(r)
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
    """For each item, the entry that backs its last sign-off: same day, or later."""
    rows = conn.execute("SELECT i.id AS item, e.id AS entry FROM items i JOIN links l ON l.target = 'item' AND l.target_id = i.id "
                        "AND l.source = 'entry' JOIN log_entries e ON e.id = l.source_id "
                        "WHERE i.aircraft_id = ? AND i.last_done_date IS NOT NULL AND e.date >= i.last_done_date "
                        "ORDER BY e.date DESC", (aircraft_id,))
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
    """Load a zip holding logbook.json and the scans it names. Loading it twice adds nothing.

    logbook.json: {"files": [{"path", "title", "kind", "book", "read_pages": [..]}],
                   "entries": [{"file": <path>, "page", "book", "date", "tach", "total_time", "text",
                                "signed_by", "check_note", "items": [<item name>]}],
                   "ads": [{"number", "title", "status", "note", "effective", "file", "page"}]}
    """
    counts = {"files": 0, "entries": 0, "links": 0, "ads": 0, "already_here": 0}
    try:
        z = zipfile.ZipFile(stream)
        data = json.loads(z.read("logbook.json"))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise ValueError("That zip doesn't contain a logbook.json file.")
    from . import advisories
    items = conn.execute("SELECT * FROM items WHERE aircraft_id = ?", (aircraft_id,)).fetchall()
    by_name = {i["name"].lower(): i["id"] for i in items}
    ids = {}
    try:
        for f in data.get("files", []):
            fid, new = library.add(conn, aircraft_id, [io.BytesIO(z.read(f["path"]))], f.get("title") or f["path"],
                                   f.get("kind", "logbook"), f.get("book"))
            ids[f["path"]] = fid
            counts["files"] += new
            for p in f.get("read_pages", []):
                mark_read(conn, fid, int(p))
        for e in data.get("entries", []):
            fields = {**e, "file_id": ids.get(e.get("file")), "date": _day(e.get("date"))}
            fields["book"] = e.get("book") if e.get("book") in library.BOOKS else "airframe"
            if conn.execute("SELECT 1 FROM log_entries WHERE aircraft_id = ? AND date IS ? AND text = ? AND file_id IS ? AND page IS ?",
                            (aircraft_id, fields["date"], e["text"], fields["file_id"], e.get("page"))).fetchone():
                counts["already_here"] += 1
                continue
            eid = save_entry(conn, aircraft_id, fields)
            counts["entries"] += 1
            named = [by_name[n.lower()] for n in e["items"] if n.lower() in by_name] if "items" in e else suggest(items, e["text"])
            counts["links"] += sum(link(conn, "entry", eid, "item", i) is not None for i in named)
        for a in data.get("ads", []):
            counts["ads"] += advisories.record(conn, aircraft_id, a["number"], a["title"], a["status"], a.get("note"),
                                               _day(a.get("effective")), ids.get(a.get("file")), a.get("page"))
        conn.commit()
    except (KeyError, TypeError, ValueError, sqlite3.Error) as err:
        conn.rollback()
        raise ValueError(f"The logbook file has a problem: {err}")
    return counts
