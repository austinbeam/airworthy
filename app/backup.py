"""Nightly copies of the database and files, and a single zip to download."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import date, datetime
from pathlib import Path

from . import db, library

KEEP_DAYS = 14
KEEP_MONTHS = 12


def folder() -> Path | None:
    if db.db_path() == ":memory:":
        return None
    return Path(os.environ.get("BACKUP_DIR") or Path(db.db_path()).parent / "backups")


def snapshot(conn, out: Path) -> None:
    """A consistent copy, safe while the app is running."""
    tmp = out.with_suffix(".part")
    tmp.unlink(missing_ok=True)
    copy = sqlite3.connect(tmp)
    # Read through a separate connection, so a half-finished change on the main one can't get in the way.
    source = conn if db.db_path() == ":memory:" else sqlite3.connect(db.db_path(), timeout=30)
    try:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE")  # one file, with nothing left beside it
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("the backup copy failed its integrity check")
    finally:
        copy.close()
        if source is not conn:
            source.close()
    os.replace(tmp, out)


def run(conn, today: date | None = None) -> Path | None:
    """Make today's backup if there isn't one yet, then clear out old ones."""
    today = today or date.today()
    where = folder()
    if where is None:
        return None
    where.mkdir(parents=True, exist_ok=True)
    out = where / f"tracker-{today.isoformat()}.db"
    if out.exists():
        return None
    snapshot(conn, out)
    if separate():
        # Stored files never change, so only new ones need copying.
        (where / "files").mkdir(exist_ok=True)
        for f in library.folder().iterdir():
            if f.is_file() and f.suffix != ".part" and not (where / "files" / f.name).exists():
                part = where / "files" / (f.name + ".part")
                shutil.copyfile(f, part)
                os.replace(part, where / "files" / f.name)
    daily = sorted(where.glob("tracker-????-??-??.db"), reverse=True)
    monthly = {}
    for f in daily:
        monthly[f.stem[8:15]] = f  # the oldest backup of each month
    keep = set(daily[:KEEP_DAYS]) | set(list(monthly.values())[:KEEP_MONTHS])
    for f in daily:
        if f not in keep:
            f.unlink()
    return out


def separate() -> bool:
    """Whether backups go somewhere other than the app's own data folder."""
    where = folder()
    return where is not None and not where.resolve().is_relative_to(Path(db.db_path()).parent.resolve())


def latest() -> str | None:
    where = folder()
    found = sorted(where.glob("tracker-????-??-??.db")) if where and where.exists() else []
    return found[-1].stem[8:] if found else None


def zip_all(conn) -> Path:
    """Everything needed to restore, as one zip in a temp file the caller deletes."""
    fd, name = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    with tempfile.TemporaryDirectory() as d, zipfile.ZipFile(name, "w", zipfile.ZIP_STORED) as z:
        copy = Path(d) / "tracker.db"
        snapshot(conn, copy)
        z.write(copy, "tracker.db", zipfile.ZIP_DEFLATED)
        for f in library.folder().iterdir():
            if f.is_file() and f.suffix != ".part":
                z.write(f, f"files/{f.name}")
        z.writestr("README.txt", f"airworthy backup, {datetime.now():%Y-%m-%d %H:%M}\n\nTo restore: stop airworthy, delete tracker.db, "
                                 "tracker.db-wal and tracker.db-shm from its data folder,\nunzip this into that folder, and start it again.\n")
    return Path(name)
