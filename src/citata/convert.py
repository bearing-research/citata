"""Turn a Word or PDF original into the plain text a splitter reads: one paragraph per line.

The splitters cut on line starts, so what matters is that every paragraph starts a line and no paragraph is broken
across lines. Word files carry their paragraphs; PDFs carry only positioned lines, so paragraphs are rebuilt from
the layout:

- a page set in two columns (as gazettes are) is read column by column, in bands split at lines that cross the
  gutter (a title over both columns); each column has its own margins;
- page numbers, and header or footer lines repeated on a third of the pages or more, are dropped;
- a line starts a new paragraph when it is indented or centred (Chinese text indents every paragraph), when the
  line above stopped short of the right margin, or when the gap above it is wider than the usual line spacing;
  otherwise it continues the line above, joined without a space (a space only between two Latin letters or digits);
- tables found by pdfplumber become one line per row, cells separated by tabs;
- Kangxi radicals and CJK compatibility ideographs, which some PDF fonts map to and which look like ordinary
  characters, are replaced by the ordinary ones.

The result is for a person to proofread before it is loaded: conversion is not exact, and what it could not do well
is listed in `warnings` (pages with no text layer need OCR first; Word paragraphs with automatic numbering lose the
number, which is not part of the text). Footnotes, and text of other documents printed on the same page (a gazette
runs one document into the next), stay in the text; a splitter's checks catch some of this, not all. Prefer the
Word file where an issuer publishes both. Needs the `convert` extra (`pdfplumber`, `python-docx`).
"""

from __future__ import annotations

import re
import statistics
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SUFFIXES = (".docx", ".pdf")

RE_PAGE_NUMBER = re.compile(
    r"^[\s\-—–－·•]*(?:\d+|[ivxlcIVXLC]+|第\s*\d+\s*页(?:\s*[,，/]?\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+)[\s\-—–－·•]*$"
)
WRAPPERS = {"sdt", "sdtContent", "customXml", "smartTag", "ins", "moveTo"}
RE_LATIN_END = re.compile(r"[A-Za-z0-9]$")
RE_LATIN_START = re.compile(r"^[A-Za-z0-9]")


class ConversionError(Exception):
    """The file could not be converted: not a format this module converts, or a damaged file."""


@dataclass
class Conversion:
    text: str
    warnings: list[str] = field(default_factory=list)


def convert(path: Path) -> Conversion:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return docx_to_text(path)
    if suffix == ".pdf":
        return pdf_to_text(path)
    raise ConversionError(f"{path.name}: can convert {', '.join(SUFFIXES)} only")


def fix_chars(text: str) -> str:
    """Replace Kangxi radicals (U+2F00..U+2FDF) and CJK compatibility ideographs (U+F900..U+FAFF) with the
    ordinary ideographs they stand for (Unicode's own compatibility mappings). Nothing else is normalised:
    full-width punctuation and the ideographic space stay as they are. The CJK radicals supplement (U+2E80..U+2EFF)
    has no such mapping for most of its characters; `leftover_radicals` finds them, for a warning."""
    return "".join(unicodedata.normalize("NFKC", c) if "⼀" <= c <= "⿟" or "豈" <= c <= "﫿" else c for c in text)


def leftover_radicals(text: str) -> list[str]:
    """Characters from the CJK radicals supplement (U+2E80..U+2EFF) or the Kangxi radicals that are still in the
    text: they look like ordinary ideographs but are not, so search and quote checks miss the words they are in."""
    return sorted({c for c in text if "⺀" <= c <= "⿟"})


def _finish(text: str, warnings: list[str]) -> Conversion:
    text = fix_chars(text)
    left = leftover_radicals(text)
    if left:
        warnings.append(f"radical characters that look like ideographs remain ({' '.join(left)}): replace them by hand")
    return Conversion(text, warnings)


# Word


def docx_to_text(path: Path) -> Conversion:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    from docx.opc.exceptions import PackageNotFoundError
    from lxml.etree import XMLSyntaxError

    try:
        document = docx.Document(str(path))
    except PackageNotFoundError as e:  # not a zip file, or not found
        raise ConversionError(f"{path.name} is not a Word (.docx) file") from e
    except (KeyError, zipfile.BadZipFile, XMLSyntaxError) as e:  # a zip without the parts, or broken XML in them
        raise ConversionError(f"{path.name} is a damaged Word file: {e}") from e
    lines: list[str] = []
    numbered = 0
    skipped: set[str] = set()

    def walk(parent) -> None:
        nonlocal numbered
        for el in parent.iterchildren():
            tag = el.tag.rsplit("}", 1)[-1]
            if tag == "p":
                p = Paragraph(el, document)
                if p.text.strip() and _numbered(p):
                    numbered += 1
                lines.extend(p.text.split("\n"))  # a line break inside a paragraph is kept as a line break
            elif tag == "tbl":
                for row in Table(el, document).rows:
                    cells, seen = [], set()
                    for c in row.cells:  # a merged cell is returned once per grid column it spans
                        if id(c._tc) not in seen:
                            seen.add(id(c._tc))
                            cells.append(c.text)
                    lines.append(_row(cells))
            elif tag in WRAPPERS:  # content controls and other wrappers: read what is inside
                walk(el)
            elif tag != "sectPr" and "".join(el.itertext()).strip():
                skipped.add(tag)

    walk(document.element.body)
    warnings = []
    if numbered:
        warnings.append(
            f"{numbered} paragraphs use Word's automatic numbering; their numbers are not in the text, "
            "so a splitter will not see them"
        )
    if skipped:
        warnings.append(f"text in Word elements that were not read: {', '.join(sorted(skipped))}")
    return _finish("\n".join(lines).rstrip("\n") + "\n", warnings)


def _numbered(p) -> bool:
    """Whether Word numbers this paragraph itself, directly or through its style (numId 0 switches it off)."""
    sources = [p._p.pPr]
    style = p.style
    while style is not None:
        sources.append(style.element.pPr)
        style = style.base_style
    for ppr in sources:
        num = ppr.numPr if ppr is not None else None
        if num is not None and num.numId is not None:
            return num.numId.val != 0
    return False


def _row(cells) -> str:
    """One table row: cells in order, each on one line, separated by tabs. Empty cells are kept, so columns line up."""
    return "\t".join(" ".join(c.split()) for c in cells)


# PDF


@dataclass
class _Line:
    page: int
    x0: float
    x1: float
    top: float
    bottom: float
    text: str
    table: bool = False
    block: int = 0  # reading order on the page: a band across the page, or one column of a band
    column: str = ""  # "L" or "R" in a two-column band, "" otherwise; each has its own margins
    page_height: float = 0.0  # this line's page; 0 means the height passed to `paragraphs`


def pdf_to_text(path: Path) -> Conversion:
    import pdfplumber
    from pdfminer.pdftypes import PDFException
    from pdfminer.psexceptions import PSException
    from pdfplumber.utils.exceptions import PdfminerException

    warnings: list[str] = []
    lines: list[_Line] = []
    sizes: list[float] = []  # font sizes: the em, which a Chinese character's width equals
    page_width = page_height = 0.0
    try:
        with pdfplumber.open(str(path)) as pdf:
            for pno, page in enumerate(pdf.pages, 1):
                page_width, page_height = float(page.width), float(page.height)
                if not page.chars:
                    warnings.append(f"page {pno} has no text layer (a scan?): it needs OCR, and is left out")
                    continue
                sizes += [float(c["size"]) for c in page.chars]
                lines += _page_lines(page, pno, statistics.median(float(c["size"]) for c in page.chars))
    except (PdfminerException, PDFException, PSException) as e:  # not a PDF, or a damaged one
        raise ConversionError(f"{path.name} is not a readable PDF: {e}") from e
    if not lines:
        return Conversion("", [*warnings, "no text found"])
    em = statistics.median(sizes)
    return _finish(paragraphs(lines, em, page_width, page_height), warnings)


def _page_lines(page, pno: int, em: float) -> list[_Line]:
    """The page's lines in reading order: tables as tab-separated rows; a two-column layout (as in gazettes) read
    column by column, band by band, where a band is the stretch between lines that cross the gutter. A character
    belongs to the region its centre is in, so none is read twice."""
    width, height = float(page.width), float(page.height)
    regions = _regions(page, width, height, em)  # (block, column, x0, top, x1, bottom), in reading order

    def region_of(x: float, y: float) -> tuple[int, str]:
        for block, column, x0, top, x1, bottom in regions:
            if x0 <= x < x1 and top <= y < bottom:
                return block, column
        return regions[-1][0], regions[-1][1]

    out: list[_Line] = []
    tables = [t for t in page.find_tables() if len(t.rows) > 1 and len(t.columns) > 1]
    boxes = [t.bbox for t in tables]
    for t in tables:
        x0, top, x1, bottom = t.bbox
        block, column = region_of((x0 + x1) / 2, (top + bottom) / 2)
        rows = [_row(c or "" for c in r) for r in t.extract()]
        out += [_Line(pno, x0, x1, top + i * 1e-3, bottom, r, True, block, column, height) for i, r in enumerate(rows)]
    for block, column, x0, top, x1, bottom in regions:

        def inside(o, x0=x0, top=top, x1=x1, bottom=bottom) -> bool:
            if "x0" not in o or "top" not in o:
                return True
            return x0 <= (o["x0"] + o["x1"]) / 2 < x1 and top <= (o["top"] + o["bottom"]) / 2 < bottom

        for ln in page.filter(inside).extract_text_lines(layout=False, strip=True, return_chars=False):
            mid = (ln["top"] + ln["bottom"]) / 2
            if any(b[1] <= mid <= b[3] and b[0] <= ln["x0"] <= b[2] for b in boxes):
                continue
            out.append(
                _Line(pno, ln["x0"], ln["x1"], ln["top"], ln["bottom"], ln["text"], False, block, column, height)
            )
    return out


def _regions(page, width: float, height: float, em: float) -> list[tuple[int, str, float, float, float, float]]:
    """Regions of the page in reading order: the whole page, or for two columns, bands across the page cut at the
    lines that cross the gutter (a title over both columns), each band between them split into left and right."""
    gutter = _gutter(page.chars, width, em)
    if gutter is None:
        return [(0, "", 0.0, 0.0, width + 1, height + 1)]
    reach = 0.25 * em  # a character crosses only if it reaches well into both sides (not one set a little out)
    crossing = sorted(
        (c["top"], c["bottom"])
        for c in page.chars
        if c["text"].strip() and c["x0"] < gutter - reach and c["x1"] > gutter + reach
    )
    spans: list[list[float]] = []
    for top, bottom in crossing:
        if spans and top <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], bottom)
        else:
            spans.append([top, bottom])
    cuts = [0.0]
    for top, bottom in spans:
        cuts += [max(cuts[-1], top - 0.5), min(height + 1, bottom + 0.5)]
    cuts.append(height + 1)
    out: list[tuple[int, str, float, float, float, float]] = []
    block = 0
    for i, (top, bottom) in enumerate(zip(cuts, cuts[1:], strict=False)):
        if bottom <= top:
            continue
        if i % 2:  # a band of lines across the gutter
            out.append((block, "", 0.0, top, width + 1, bottom))
            block += 1
        else:
            out += [(block, "L", 0.0, top, gutter, bottom), (block + 1, "R", gutter, top, width + 1, bottom)]
            block += 2
    return out


def _gutter(chars: list[dict], width: float, em: float) -> float | None:
    """The x of the gap between two columns, or None for a single column: the widest stretch in the middle third
    of the page, at least one em wide, that at most 2% of the characters cross, with at least a quarter of the
    characters on each side."""
    if len(chars) < 200:
        return None
    cover = [0] * (int(width) + 1)
    for c in chars:
        for x in range(max(0, int(c["x0"])), min(len(cover), int(c["x1"]) + 1)):
            cover[x] += 1
    limit = 0.02 * len(chars)
    best: tuple[int, int] | None = None
    x = int(width / 3)
    while x < int(2 * width / 3):
        if cover[x] <= limit:
            start = x
            while x < int(2 * width / 3) and cover[x] <= limit:
                x += 1
            if best is None or x - start > best[1] - best[0]:
                best = (start, x)
        x += 1
    if best is None or best[1] - best[0] < em:
        return None
    g = (best[0] + best[1]) / 2
    left = sum(1 for c in chars if c["x1"] <= g)
    if min(left, len(chars) - left) < 0.25 * len(chars):
        return None
    return g


def paragraphs(lines: list[_Line], em: float, page_width: float, page_height: float) -> str:
    """Rebuild paragraphs from positioned lines (see the module's docstring); one paragraph per output line."""
    lines = sorted(lines, key=lambda ln: (ln.page, ln.block, ln.top, ln.x0))
    lines = _drop_furniture(lines, page_height)
    text_lines = [ln for ln in lines if not ln.table]
    if not lines:
        return ""
    margins = {}
    for col in {ln.column for ln in text_lines}:
        xs = [ln for ln in text_lines if ln.column == col]
        margins[col] = (_edge([ln.x0 for ln in xs], min), _edge([ln.x1 for ln in xs], max))
    gaps = [
        b.top - a.bottom
        for a, b in zip(text_lines, text_lines[1:], strict=False)
        if (a.page, a.block) == (b.page, b.block)
    ]
    gap = statistics.median([g for g in gaps if g > 0] or [em])

    paras: list[str] = []
    prev: _Line | None = None
    for ln in lines:
        if ln.table or prev is None or prev.table or _starts_paragraph(ln, prev, margins, em, gap):
            paras.append(ln.text)
        else:
            sep = " " if RE_LATIN_END.search(paras[-1]) and RE_LATIN_START.match(ln.text) else ""
            paras[-1] += sep + ln.text
        prev = ln
    return "\n".join(paras) + "\n"


def _edge(values: list[float], pick) -> float:
    """The text block's left (pick=min) or right (pick=max) edge: the outermost position that at least 5% of lines
    share. Not the most common one: in a short document most paragraphs may be a single, indented line."""
    counts = Counter(round(v) for v in values)
    common = [v for v, n in counts.items() if n >= max(2, 0.05 * len(values))]
    return float(pick(common or [counts.most_common(1)[0][0]]))


def _starts_paragraph(ln: _Line, prev: _Line, margins: dict, em: float, gap: float) -> bool:
    left, right = margins[ln.column]
    p_left, p_right = margins[prev.column]
    if ln.x0 > left + 0.5 * em:  # indented or centred
        return True
    if prev.x1 < p_right - 1.5 * em:  # the line above stopped short: its paragraph ended
        return True
    return (ln.page, ln.block) == (prev.page, prev.block) and ln.top - prev.bottom > 1.8 * gap


def _drop_furniture(lines: list[_Line], page_height: float) -> list[_Line]:
    """Drop page numbers and running headers or footers: lines in the top or bottom tenth of a page that are a page
    number, or whose text (digits ignored) recurs on at least a third of the pages (odd and even pages often carry
    different ones)."""
    pages = len({ln.page for ln in lines})

    def edge(ln: _Line) -> bool:
        h = ln.page_height or page_height  # pages may differ in size (a landscape annex)
        return ln.top < h * 0.1 or ln.bottom > h * 0.9

    def key(ln: _Line) -> str:
        return re.sub(r"\d+", "#", "".join(ln.text.split()))

    recurring = Counter(k for k, _ in {(key(ln), ln.page) for ln in lines if edge(ln) and not ln.table})
    out = []
    for ln in lines:
        if not ln.table and edge(ln):
            if RE_PAGE_NUMBER.match(ln.text) or (pages >= 3 and recurring[key(ln)] >= max(2, pages / 3)):
                continue
        out.append(ln)
    return out
