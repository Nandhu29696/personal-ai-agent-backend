"""Reading text out of an uploaded file: PDF, Word (.docx) and plain text.

Scanned pages and photos have no text layer: they are read with OCR (`ocr.py`, Tesseract on
this server). Without Tesseract they are kept, but can't be used to answer questions.
"""

import html
import io
import re
import time
import zipfile
from typing import Literal

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.documents import ocr

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 300
MAX_UNZIPPED = 50 * 1024 * 1024  # a .docx that expands past this is refused (zip bomb)
MAX_OCR_PAGES = 15  # pages (or photos) read by OCR in one file
OCR_SECONDS = 90  # all of a file's OCR together

Kind = Literal["pdf", "docx", "txt", "image"]
MIME: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
    "image": "image/png",
}


class Unreadable(Exception):
    """The file can't be used; the message is shown to the user."""


def kind_of(filename: str, data: bytes) -> Kind | None:
    """What the file really is, from its first bytes, and the name has to agree."""
    name = filename.lower()
    if data.startswith(b"%PDF-") and name.endswith(".pdf"):
        return "pdf"
    if data.startswith(b"PK") and name.endswith(".docx"):
        return "docx"
    if name.endswith((".txt", ".md")) and b"\x00" not in data[:4096]:
        return "txt"
    if (data.startswith(b"\x89PNG\r\n\x1a\n") and name.endswith(".png")) or (
            data.startswith(b"\xff\xd8\xff") and name.endswith((".jpg", ".jpeg"))):
        return "image"
    return None


def mime_of(kind: Kind, data: bytes) -> str:
    return "image/jpeg" if kind == "image" and data.startswith(b"\xff\xd8") else MIME[kind]


def _pdf(data: bytes) -> list[tuple[int | None, str]]:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Unreadable("This PDF is password-protected.")
        pages = []
        deadline = time.monotonic() + OCR_SECONDS
        scanned = 0
        for number, page in enumerate(reader.pages[:MAX_PAGES], start=1):
            text = page.extract_text() or ""
            if len(text.split()) < 3 and scanned < MAX_OCR_PAGES and ocr.available():
                scanned += 1  # a page that is only a picture: read the picture
                text = _ocr_page(page, deadline)
            pages.append((number, text))
        return pages
    except Unreadable:
        raise
    except (PyPdfError, ValueError, KeyError, OSError, RecursionError) as exc:
        raise Unreadable("This PDF couldn't be read.") from exc


def _ocr_page(page: object, deadline: float) -> str:
    """The text in the pictures on one PDF page ("" if none can be read)."""
    found = []
    try:
        for image in list(page.images)[:4]:  # type: ignore[attr-defined]
            try:
                found.append(ocr.read_image(image.data, deadline))
            except ocr.OcrError:
                continue
    except (PyPdfError, ValueError, KeyError, OSError, NotImplementedError, RecursionError):
        return ""
    return "\n".join(found)


def _image(data: bytes) -> list[tuple[int | None, str]]:
    if not ocr.available():
        raise Unreadable("Photos can't be read here yet: text recognition isn't set up.")
    try:
        return [(None, ocr.read_image(data, time.monotonic() + OCR_SECONDS))]
    except ocr.OcrError as exc:
        raise Unreadable("This picture couldn't be read.") from exc


def _docx(data: bytes) -> list[tuple[int | None, str]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_UNZIPPED:
                raise Unreadable("This document is too large to read.")
            xml = z.read(info).decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise Unreadable("This Word file couldn't be read.") from exc
    xml = re.sub(r"</w:p>|<w:br\s*/?>|<w:tab\s*/?>", "\n", xml)
    return [(None, html.unescape(re.sub(r"<[^>]+>", "", xml)))]


def extract(kind: Kind, data: bytes) -> list[tuple[int | None, str]]:
    """(page, text) for each page (a Word or text file is one block). Raises Unreadable."""
    if kind == "pdf":
        pages = _pdf(data)
    elif kind == "docx":
        pages = _docx(data)
    elif kind == "image":
        pages = _image(data)
    else:
        pages = [(None, data.decode("utf-8", errors="replace"))]
    pages = [(p, re.sub(r"[ \t]+", " ", t).strip()) for p, t in pages]
    if not any(len(t.split()) >= 3 for _, t in pages):
        raise Unreadable(
            "No text found." if ocr.available() else
            "No text found. Scanned pages and photos can't be read until text recognition "
            "is set up.")
    return pages
