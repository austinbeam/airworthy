"""Stores uploaded scans and photos, and draws their pages as images."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
import threading
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageOps

from . import db

BOOKS = {"airframe": "Airframe", "engine": "Engine", "propeller": "Propeller", "avionics": "Avionics"}
KINDS = {"logbook": "Logbook pages", "document": "Document", "photo": "Photo"}
EXT = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
_pdf_lock = threading.Lock()  # pdfium isn't thread-safe


def folder() -> Path:
    base = db.db_path()
    path = Path(os.environ.get("FILES_DIR") or
                (Path(tempfile.gettempdir()) / "airworthy-files" if base == ":memory:" else Path(base).parent / "files"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def sniff(head: bytes) -> str:
    """The real type, from the bytes. Only types a browser shows safely are accepted."""
    if b"%PDF-" in head[:1024]:
        return "application/pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[4:8] == b"ftyp":
        raise ValueError("That photo is HEIC, which most browsers can't show. Set the camera to JPEG, or share it as JPEG.")
    raise ValueError("Upload a PDF, JPEG, PNG or WebP file.")


def path_of(row) -> Path:
    return folder() / (row["sha256"] + EXT[row["mime"]])


def _keep(tmp: Path, mime: str) -> str:
    with open(tmp, "rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    os.replace(tmp, folder() / (sha + EXT[mime]))
    return sha


def _temp() -> Path:
    fd, name = tempfile.mkstemp(dir=folder(), suffix=".part")
    os.close(fd)
    return Path(name)


def _count(path: Path, mime: str) -> int:
    if mime != "application/pdf":
        with Image.open(path) as im:
            im.verify()
        return 1
    with _pdf_lock:
        try:
            pdf = pdfium.PdfDocument(path)
        except pdfium.PdfiumError:
            raise ValueError("That PDF can't be opened. It may be damaged or password-protected.")
        n = len(pdf)
        pdf.close()
    if n == 0:
        raise ValueError("That PDF has no pages.")
    return n


def store(streams: list) -> tuple[str, str, int]:
    """Save one upload, or several photos as one PDF in the order given. Returns (sha256, mime, pages)."""
    tmp = _temp()
    try:
        if len(streams) == 1:
            mime = sniff(streams[0].read(1024))
            streams[0].seek(0)
            with open(tmp, "wb") as out:
                shutil.copyfileobj(streams[0], out, 1 << 20)
            pages = _count(tmp, mime)
        else:
            mime, pages = "application/pdf", _photos_to_pdf(streams, tmp)
        return _keep(tmp, mime), mime, pages
    except (OSError, Image.DecompressionBombError) as e:
        raise ValueError(f"That file couldn't be read: {e}")
    finally:
        tmp.unlink(missing_ok=True)


def _photos_to_pdf(streams, out: Path) -> int:
    with _pdf_lock:
        pdf = pdfium.PdfDocument.new()
        for s in streams:
            if sniff(s.read(1024)) == "application/pdf":
                raise ValueError("Upload PDFs one at a time. Several photos together are fine.")
            s.seek(0)
            data = io.BytesIO(s.read())
            with Image.open(data) as im:
                turned = im.getexif().get(0x0112, 1) != 1
                if im.format != "JPEG" or im.mode not in ("RGB", "L") or turned:
                    fixed = ImageOps.exif_transpose(im).convert("RGB")
                    data = io.BytesIO()
                    fixed.save(data, "JPEG", quality=92)
                    size = fixed.size
                else:
                    size = im.size
            data.seek(0)
            w, h = (x * 612 / size[0] for x in size)  # letter width; the photo keeps its full resolution
            page = pdf.new_page(w, h)
            image = pdfium.PdfImage.new(pdf)
            image.load_jpeg(data, inline=True)
            image.set_matrix(pdfium.PdfMatrix().scale(w, h))
            page.insert_obj(image)
            page.gen_content()
            page.close()
        pdf.save(out)
        pdf.close()
    return len(streams)


def page_image(row, page: int, width: int) -> Path:
    """A JPEG of one page, drawn once and kept."""
    if not 1 <= page <= row["pages"]:
        raise ValueError("No such page")
    cache = folder() / "pages"
    cache.mkdir(exist_ok=True)
    out = cache / f"{row['sha256']}-{page}-{width}.jpg"
    if out.exists():
        return out
    if row["mime"] == "application/pdf":
        with _pdf_lock:
            pdf = pdfium.PdfDocument(path_of(row))
            pg = pdf[page - 1]
            # A freak page size shouldn't use all the memory.
            scale = min(width / pg.get_width(), 4 * width / pg.get_height())
            im = pg.render(scale=scale).to_pil().convert("RGB")
            pdf.close()
    else:
        with Image.open(path_of(row)) as src:
            im = ImageOps.exif_transpose(src).convert("RGB")
        im.thumbnail((width, width * 4))
    tmp = out.with_suffix(f".{threading.get_ident()}.part")
    im.save(tmp, "JPEG", quality=82)
    os.replace(tmp, out)
    return out


def add(conn, aircraft_id: int, streams: list, title: str, kind: str = "logbook", book: str | None = None) -> tuple[int, bool]:
    """Save a file. The same file uploaded again returns the first one. Returns (id, added)."""
    sha, mime, pages = store(streams)
    old = conn.execute("SELECT id FROM files WHERE aircraft_id = ? AND sha256 = ?", (aircraft_id, sha)).fetchone()
    if old:
        return old["id"], False
    cur = conn.execute("INSERT INTO files (aircraft_id, kind, book, title, sha256, mime, pages) VALUES (?,?,?,?,?,?,?)",
                       (aircraft_id, kind if kind in KINDS else "document", book if kind == "logbook" and book in BOOKS else None,
                        title, sha, mime, pages))
    return cur.lastrowid, True
