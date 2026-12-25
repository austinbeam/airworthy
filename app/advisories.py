"""Looks for new airworthiness directives in the Federal Register, which publishes every FAA AD."""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from datetime import date, timedelta

from . import db, logbook

API = "https://www.federalregister.gov/api/v1/documents.json"
FIELDS = ["document_number", "title", "abstract", "html_url", "publication_date", "type", "docket_ids"]


def terms(ac) -> list[str]:
    """What to search for: the owner's list, or the model numbers from the aircraft details."""
    if ac["ad_terms"]:
        return [t.strip() for t in ac["ad_terms"].splitlines() if t.strip()]
    out = []
    for text in (ac["make_model"], ac["engine"], ac["propeller"]):
        out += [w for w in re.findall(r"[A-Z0-9][A-Z0-9-]*", (text or "").upper()) if re.search(r"\d", w) and len(w) > 2][:1]
    return out


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "airworthy (self-hosted aircraft tracker)"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except OSError as e:
        raise OSError(f"The Federal Register site didn't answer ({getattr(e, 'code', None) or 'no connection'}).") from e


def search(term: str, since: str) -> list[dict]:
    query = [("conditions[agencies][]", "federal-aviation-administration"), ("conditions[type][]", "RULE"),
             ("conditions[type][]", "PRORULE"), ("conditions[term]", f'"Airworthiness Directives" "{term}"'),
             ("conditions[publication_date][gte]", since), ("order", "newest"), ("per_page", "200")]
    query += [("fields[]", f) for f in FIELDS]
    data = json.loads(_get(API + "?" + urllib.parse.urlencode(query)))
    return [d for d in data.get("results") or [] if "airworthiness directive" in (d["title"] or "").lower()]


def ad_number(doc: dict) -> str | None:
    """The AD's own number, which a final rule lists beside its docket: 'AD 2015-19-07'."""
    if doc["type"] != "Rule":
        return None
    m = re.search(r"\bAD (\d{2,4}-\d{2}-\d{2})\b", " ".join(doc.get("docket_ids") or []))
    return m.group(1) if m else None


def check(conn, ac, today: date | None = None, find=search, number=ad_number) -> int:
    """Look for notices not seen before. Returns how many need a look."""
    today = today or date.today()
    key = f"ad_checked:{ac['id']}"
    done = json.loads(db.get_setting(conn, key) or "{}")  # term -> date of its last search
    found = 0
    for term in terms(ac):
        first = term not in done
        # Overlap a little: notices can be listed late.
        since = "1994-01-01" if first else (date.fromisoformat(done[term]) - timedelta(days=30)).isoformat()
        # Fetch everything first, so the database isn't locked while waiting on the network.
        seen = {r["document"] for r in conn.execute("SELECT document FROM ad_notices WHERE aircraft_id = ?", (ac["id"],))}
        docs = [d for d in find(term, since) if d["document_number"] not in seen]
        docs = [(d, number(d)) for d in docs]
        for d, num in docs:
            known = find_ad(conn, ac["id"], num) if num else None
            if known:  # already in the aircraft's AD record, so just add the link
                conn.execute("UPDATE ad_notices SET url = ?, term = ?, document = ? WHERE id = ?",
                             (d["html_url"], term, d["document_number"], known["id"]))
                continue
            # Everything from before the watch began goes in a separate list, not the "new" one.
            recent = d["publication_date"] >= (today - timedelta(days=60)).isoformat()
            if d["type"] != "Rule" and d["publication_date"] < (today - timedelta(days=730)).isoformat():
                continue  # an old proposal has long since become an AD or been dropped
            conn.execute("INSERT INTO ad_notices (aircraft_id, document, ad_number, title, abstract, url, published, proposed, term, status) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (ac["id"], d["document_number"], num, d["title"], d["abstract"], d["html_url"], d["publication_date"],
                          int(d["type"] != "Rule"), term, "new" if recent or not first else "earlier"))
            found += recent or not first
        done[term] = today.isoformat()
        db.set_setting(conn, key, json.dumps(done))
        conn.commit()
    return found


STATUSES = {"new": "New", "earlier": "Not reviewed", "applies": "Applies", "done": "Complied with",
            "not_applicable": "Doesn't apply", "superseded": "Superseded"}


def find_ad(conn, aircraft_id: int, number: str):
    want = logbook.ad_numbers(number)
    return next((r for r in conn.execute("SELECT * FROM ad_notices WHERE aircraft_id = ? AND ad_number IS NOT NULL", (aircraft_id,))
                 if want & logbook.ad_numbers(r["ad_number"])), None)


def record(conn, aircraft_id: int, number: str, title: str, status: str, note=None, effective=None, file_id=None, page=None) -> bool:
    """Add or update one line of the aircraft's AD record. Returns True if it's new."""
    if status not in STATUSES:
        raise ValueError(f"AD status must be one of {list(STATUSES)}")
    known = find_ad(conn, aircraft_id, number)
    if known:
        conn.execute("UPDATE ad_notices SET status = ?, note = ?, file_id = COALESCE(?, file_id), page = COALESCE(?, page) WHERE id = ?",
                     (status, note, file_id, page, known["id"]))
        return False
    conn.execute("INSERT INTO ad_notices (aircraft_id, document, ad_number, title, published, status, note, file_id, page) "
                 "VALUES (?,?,?,?,?,?,?,?,?)", (aircraft_id, f"ad:{number}", number, title, effective or "", status, note, file_id, page))
    return True


def last_check(conn, ac) -> str | None:
    done = json.loads(db.get_setting(conn, f"ad_checked:{ac['id']}") or "{}")
    return min(done.values()) if done and all(t in done for t in terms(ac)) else None


def notices(conn, aircraft_id: int) -> list[dict]:
    """Every notice, with the item that already tracks it if there is one."""
    items = conn.execute("SELECT * FROM items WHERE aircraft_id = ?", (aircraft_id,)).fetchall()
    out = []
    for r in conn.execute("SELECT * FROM ad_notices WHERE aircraft_id = ? ORDER BY published DESC", (aircraft_id,)):
        n = dict(r)
        nums = logbook.ad_numbers(n["ad_number"] or "")
        n["item"] = next((i for i in items if nums and nums & logbook.ad_numbers(f"{i['name']} {i['reference'] or ''}")), None)
        out.append(n)
    return out
