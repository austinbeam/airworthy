"""Reminder notifications: email (SMTP) and/or a Home Assistant webhook.

Sends at most one message per day, and only when something is due soon,
overdue, or has changed status since the last message.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import urllib.request
from datetime import date
from email.message import EmailMessage

from . import db, due

log = logging.getLogger(__name__)


def build_digest(conn, today: date | None = None) -> tuple[str, list[str], str]:
    """Return (subject, lines, fingerprint) covering every aircraft."""
    today = today or date.today()
    lines: list[str] = []
    for ac in db.all_aircraft(conn):
        s = db.status_summary(conn, ac["id"], today)
        for it, d in s["due_items"]:
            if d.status in (due.OVERDUE, due.DUE_SOON):
                lines.append(f"{ac['tail']}: {it['name']} {d.status.replace('_', ' ')} ({'; '.join(d.reasons)})")
        if s["vor"].status != due.OK:
            lines.append(f"{ac['tail']}: VOR check for IFR {s['vor'].status.replace('_', ' ')} "
                         f"({'; '.join(s['vor'].reasons)})")
        if s["unmetered"]:
            u = s["unmetered"]
            lines.append(f"{ac['tail']}: tach reading needed ({u['n']} flight{'' if u['n'] == 1 else 's'} since the last one)")
        if s["oil"]["rising"]:
            now, prev = s["oil"]["periods"][-1], s["oil"]["periods"][-2]
            lines.append(f"{ac['tail']}: oil use rising ({now['hrs_per_qt']} hours per quart since {now['since']}, "
                         f"was {prev['hrs_per_qt']})")
        for sq in s["squawks"]:
            if sq["grounding"]:
                lines.append(f"{ac['tail']}: grounding squawk open: {sq['title']}")
    subject = f"Aircraft reminders: {len(lines)} item{'s' if len(lines) != 1 else ''}"
    fingerprint = "\n".join(sorted(l.split(" (")[0] for l in lines))
    return subject, lines, fingerprint


def send_email(subject: str, body: str) -> None:
    host = os.environ.get("SMTP_HOST")
    to = os.environ.get("NOTIFY_EMAIL_TO")
    if not host or not to:
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USER", to))
    msg["To"] = to
    msg.set_content(body)
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=30) as s:
        s.starttls()
        if os.environ.get("SMTP_USER"):
            s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
        s.send_message(msg)


def send_home_assistant(subject: str, lines: list[str]) -> None:
    url = os.environ.get("HA_WEBHOOK_URL")
    if not url:
        return
    data = json.dumps({"title": subject, "message": "\n".join(lines), "items": lines}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()


def run_daily(conn, today: date | None = None, force: bool = False) -> dict:
    today = today or date.today()
    if not force and db.get_setting(conn, "notify_last_date") == today.isoformat():
        return {"sent": False, "reason": "already ran today"}
    subject, lines, fp = build_digest(conn, today)
    db.set_setting(conn, "notify_last_date", today.isoformat())
    weekly = today.weekday() == 0  # Monday: repeat outstanding items even if nothing changed
    if not lines or (not force and fp == db.get_setting(conn, "notify_last_fp") and not weekly):
        return {"sent": False, "reason": "nothing new", "lines": lines}
    body = "\n".join(lines)
    for sender in (lambda: send_email(subject, body), lambda: send_home_assistant(subject, lines)):
        try:
            sender()
        except Exception:  # one channel failing shouldn't block the other
            log.exception("notification failed")
    db.set_setting(conn, "notify_last_fp", fp)
    return {"sent": True, "lines": lines}
