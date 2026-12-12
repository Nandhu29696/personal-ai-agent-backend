"""Reading text out of pictures (scanned pages, photos of reports) with Tesseract.

Everything runs on this server: the picture never goes to an outside service or to the AI
model. Tesseract is a separate program (`apt install tesseract-ocr`, or the Windows installer);
without it scanned files are still kept, they just can't be searched.
"""

import io
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.config import get_settings

MAX_PIXELS = 40_000_000  # a larger picture is refused (decompression bomb)
LONG_SIDE = 3000  # bigger pictures are shrunk: more detail doesn't help reading, it only slows
PER_IMAGE_SECONDS = 40
_WINDOWS_DEFAULT = Path("C:/Program Files/Tesseract-OCR/tesseract.exe")
# Tesseract is heavy: two at a time, however many uploads arrive together.
_slots = threading.BoundedSemaphore(2)

Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class OcrError(Exception):
    """A picture couldn't be read (the message is for the logs, not the user)."""


def _command() -> str | None:
    configured = get_settings().tesseract_cmd.strip()
    if configured:
        return configured if Path(configured).exists() or shutil.which(configured) else None
    if found := shutil.which("tesseract"):
        return found
    return str(_WINDOWS_DEFAULT) if _WINDOWS_DEFAULT.exists() else None


def available() -> bool:
    return _command() is not None


def _prepare(data: bytes) -> bytes:
    """The picture as an upright, plain grey PNG of a sensible size."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)
            img = ImageOps.grayscale(img)
            if max(img.size) > LONG_SIDE:
                img.thumbnail((LONG_SIDE, LONG_SIDE))
            out = io.BytesIO()
            img.save(out, "PNG")
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise OcrError("not a readable picture") from exc


def read_image(data: bytes, deadline: float | None = None) -> str:
    """The text in one picture. `deadline` is a `time.monotonic()` after which we give up."""
    command = _command()
    if command is None:
        raise OcrError("Tesseract is not installed")
    png = _prepare(data)
    budget = PER_IMAGE_SECONDS
    if deadline is not None:
        budget = min(budget, deadline - time.monotonic())
    if budget <= 1:
        raise OcrError("out of time")
    with _slots:
        try:
            # Our own program path and fixed arguments; the picture goes in on stdin.
            done = subprocess.run(  # noqa: S603
                [command, "stdin", "stdout", "-l", get_settings().ocr_languages, "--psm", "3"],
                input=png, capture_output=True, timeout=budget, check=False)
        except subprocess.TimeoutExpired as exc:
            raise OcrError("took too long") from exc
        except OSError as exc:
            raise OcrError("couldn't start Tesseract") from exc
    if done.returncode != 0:
        raise OcrError("Tesseract failed")
    return done.stdout.decode("utf-8", errors="replace")
