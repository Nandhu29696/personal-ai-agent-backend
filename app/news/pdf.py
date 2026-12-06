"""A small PDF writer for the news download: titles, wrapped text and clickable links.

No PDF library needed: one or more A4 pages using the standard Helvetica fonts (every PDF
reader has them). Text is encoded as Windows-1252; characters outside it show as "?".
Feed text is untrusted, so it is only ever written as escaped text, never as PDF syntax.
"""

from dataclasses import dataclass

PAGE_W, PAGE_H = 595, 842  # A4 in points
MARGIN = 50
WIDTH = PAGE_W - 2 * MARGIN

# Helvetica advance widths (1/1000 em) for ASCII 32..126, from the standard font metrics.
_HELVETICA = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]


def text_width(text: str, size: float, bold: bool = False) -> float:
    units = sum(_HELVETICA[ord(c) - 32] if 32 <= ord(c) <= 126 else 556 for c in text)
    return units * size / 1000 * (1.07 if bold else 1.0)  # bold is a little wider


def wrap(text: str, size: float, width: float = WIDTH, bold: bool = False) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        while text_width(word, size, bold) > width:  # a very long word (a URL): break it
            cut = len(word)
            while cut > 1 and text_width(word[:cut], size, bold) > width:
                cut -= 1
            if line:
                lines.append(line)
                line = ""
            lines.append(word[:cut])
            word = word[cut:]
        candidate = f"{line} {word}" if line else word
        if text_width(candidate, size, bold) <= width:
            line = candidate
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def _pdf_string(text: str) -> bytes:
    raw = text.encode("cp1252", "replace")
    return b"(" + raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") \
        .replace(b"\r", b" ").replace(b"\n", b" ") + b")"


@dataclass
class Entry:
    title: str
    meta: str  # "BBC News, The Guardian · 2 hours ago"
    summary: str
    links: list[tuple[str, str]]  # (label, https url)


class _Page:
    def __init__(self) -> None:
        self.ops: list[bytes] = []
        self.links: list[tuple[float, float, float, float, str]] = []
        self.y = PAGE_H - MARGIN


class _Writer:
    def __init__(self, footer: str) -> None:
        self.pages: list[_Page] = [_Page()]
        self.footer = footer

    @property
    def page(self) -> _Page:
        return self.pages[-1]

    def need(self, height: float) -> None:
        if self.page.y - height < MARGIN + 20:
            self.pages.append(_Page())

    def line(self, text: str, size: float, *, bold: bool = False, gray: float = 0.0,
             color: tuple[float, float, float] | None = None, gap: float = 1.35,
             link: str | None = None) -> None:
        height = size * gap
        self.need(height)
        self.page.y -= height
        rgb = color or (gray, gray, gray)
        font = b"/F2" if bold else b"/F1"
        self.page.ops.append(
            b"BT %s %.1f Tf %.3f %.3f %.3f rg %.1f %.1f Td %s Tj ET" % (
                font, size, *rgb, MARGIN, self.page.y, _pdf_string(text)))
        if link:
            w = text_width(text, size, bold)
            self.page.links.append((MARGIN, self.page.y - 2, MARGIN + w, self.page.y + size,
                                    link))

    def space(self, points: float) -> None:
        self.page.y -= points

    def rule(self) -> None:
        self.need(10)
        self.page.y -= 6
        self.page.ops.append(b"0.85 0.85 0.85 RG 0.5 w %d %.1f m %d %.1f l S" % (
            MARGIN, self.page.y, PAGE_W - MARGIN, self.page.y))
        self.page.y -= 10

    def build(self) -> bytes:
        objects: list[bytes] = []

        def add(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        catalog = add(b"")  # filled in below
        pages_obj = add(b"")
        f1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
                 b"/Encoding /WinAnsiEncoding >>")
        f2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
                 b"/Encoding /WinAnsiEncoding >>")
        kids = []
        total = len(self.pages)
        for n, page in enumerate(self.pages, 1):
            footer = (b"BT /F1 8 Tf 0.5 0.5 0.5 rg %d %d Td %s Tj ET" % (
                MARGIN, MARGIN - 20, _pdf_string(f"{self.footer} · Page {n} of {total}")))
            stream = b"\n".join([*page.ops, footer])
            content = add(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
            annots = [add(b"<< /Type /Annot /Subtype /Link /Rect [%.1f %.1f %.1f %.1f] "
                          b"/Border [0 0 0] /A << /S /URI /URI %s >> >>" % (
                              x1, y1, x2, y2, _pdf_string(url)))
                      for x1, y1, x2, y2, url in page.links]
            annot_refs = b" ".join(b"%d 0 R" % a for a in annots)
            kids.append(add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] "
                b"/Resources << /Font << /F1 %d 0 R /F2 %d 0 R >> >> /Contents %d 0 R "
                b"/Annots [%s] >>" % (pages_obj, PAGE_W, PAGE_H, f1, f2, content, annot_refs)))
        objects[catalog - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages_obj
        objects[pages_obj - 1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
            b" ".join(b"%d 0 R" % k for k in kids), len(kids))

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, body in enumerate(objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
        out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
        out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
            len(objects) + 1, catalog, xref)
        return bytes(out)


BLUE = (0.10, 0.36, 0.69)


def news_pdf(heading: str, subheading: str, entries: list[Entry], footer: str) -> bytes:
    w = _Writer(footer)
    w.line(heading, 20, bold=True, gap=1.2)
    w.line(subheading, 10, gray=0.4)
    w.rule()
    if not entries:
        w.line("No stories right now. Try again in a few minutes.", 11)
    for entry in entries:
        lines = wrap(entry.title, 13, bold=True)
        summary = wrap(entry.summary, 10) if entry.summary else []
        # Keep a story's title with its first lines; very long ones may still split.
        w.need(13 * 1.35 * len(lines) + 30 + min(len(summary), 3) * 13.5)
        for text in lines:
            w.line(text, 13, bold=True, gap=1.3)
        if entry.meta:
            w.line(entry.meta, 9, gray=0.45)
        if summary:
            w.space(2)
            for text in summary:
                w.line(text, 10, gray=0.15)
        for label, url in entry.links:
            if url.startswith("https://"):
                w.line(wrap(f"{label}: {url}", 9)[0], 9, color=BLUE, link=url)
        w.space(4)
        w.rule()
    return w.build()
