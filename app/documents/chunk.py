"""Cutting a document's text into pieces small enough to hand to the model."""

WORDS = 300
OVERLAP = 40  # words shared with the previous piece, so a sentence at the edge isn't lost
MIN_WORDS = 3


def chunks(pages: list[tuple[int | None, str]]) -> list[tuple[int | None, str]]:
    """(page, text) pieces of about 300 words. A piece never spans two pages."""
    out: list[tuple[int | None, str]] = []
    for page, text in pages:
        words = text.split()
        start = 0
        while start < len(words):
            piece = words[start:start + WORDS]
            if len(piece) >= MIN_WORDS:
                out.append((page, " ".join(piece)))
            if start + WORDS >= len(words):
                break
            start += WORDS - OVERLAP
    return out
