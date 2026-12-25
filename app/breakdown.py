"""A logbook entry in parts: title, system, work done, parts and test results.

The wording from the page stays in `text` and is never changed by any of this. An entry nobody has broken down yet
still gets a title and its compressions, read from that wording when it's shown.
"""
from __future__ import annotations

import json
import re

SYSTEMS = {"inspection": "Inspection", "engine": "Engine", "propeller": "Propeller", "fuel": "Fuel", "gear": "Landing gear",
           "controls": "Controls", "electrical": "Electrical", "avionics": "Avionics", "cabin": "Cabin", "airframe": "Airframe"}
KEYS = {"work": ("head", "text"), "parts": ("name", "pn", "sn"), "tests": ("label", "value")}
FIELDS = ["title", "summary", "system", "hobbs", "details"]

_CYLINDER = re.compile(r"#\s?(\d)\s*:?\s*(\d\d(?:\s*/\s*80)?)(?=[\s,.;]|$)")


def compressions(text: str) -> list[dict]:
    """Cylinder readings, when the entry lists four or more in order."""
    best, run = [], []
    for m in _CYLINDER.finditer(text or ""):
        if int(m[1]) != len(run) + 1 or (run and m.start() - end > 4):
            run = []
        if int(m[1]) == len(run) + 1:
            run.append({"label": f"Cyl {m[1]}", "value": re.sub(r"\s", "", m[2])})
            end = m.end()
        best = run if len(run) > len(best) else best
    return best if len(best) >= 4 else []


def _first_words(text: str) -> str:
    line = re.sub(r"^\s*(\d+\.|-)\s+", "", (text or "").strip().split("\n")[0])
    line = re.split(r"(?<=[a-z)\d])\.\s", line)[0].rstrip(".")
    return line if len(line) <= 70 else line[:70].rsplit(" ", 1)[0].rstrip(",;") + "…"


def signer(who: str | None) -> dict:
    """Name, A&P / IA ratings and whatever else was written after the name."""
    name, rest = [*re.split(r",(?!\s*Inc\b)", who or "", maxsplit=1), ""][:2]
    ratings = []
    found = re.match(r"\s*(A&P/IA|A&P IA|AP IA|A&P|AP|IA)\b(.*?)(\bIA\b)?(?=\s*(?:\(|$))", rest)
    if found:
        ratings = (["A&P"] if "P" in found[1] else []) + (["IA"] if "IA" in found[1] or found[3] else [])
        rest = found[2] + rest[found.end():]
    return {"name": name.strip(), "ratings": ratings, "rest": " ".join(rest.split()).lstrip(", ")}


def clean(fields: dict) -> dict:
    """Check a breakdown someone sent and put it in the form it's stored in. Unknown keys are refused, not dropped."""
    out = {k: (str(fields.get(k) or "").strip() or None) for k in ("title", "summary", "system")}
    if out["system"] and out["system"] not in SYSTEMS:
        raise ValueError(f"system must be one of {list(SYSTEMS)}")
    out["hobbs"] = float(fields["hobbs"]) if fields.get("hobbs") not in (None, "") else None
    details = {}
    for group, keys in KEYS.items():
        rows = []
        for row in fields.get(group) or []:
            if not isinstance(row, dict) or set(row) - set(keys):
                raise ValueError(f"Each of {group} needs {', '.join(keys)}")
            row = {k: str(row[k]).strip() for k in keys if row.get(k) is not None and str(row[k]).strip()}
            if row:
                rows.append(row)
        if rows:
            details[group] = rows
    out["details"] = json.dumps(details, ensure_ascii=False) if details else None
    return out


def view(e: dict) -> dict:
    """What the pages show for an entry."""
    details = json.loads(e["details"]) if e["details"] else {}
    out = {k: details.get(k, []) for k in KEYS}
    out["done"] = bool(e["title"] or e["details"])
    out["title"] = e["title"] or _first_words(e["text"])
    out["tests"] = out["tests"] or ([] if out["done"] else compressions(e["text"]))
    out["signer"] = signer(e["signed_by"])
    return out
