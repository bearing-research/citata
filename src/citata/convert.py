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
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SUFFIXES = (".docx", ".pdf")

RE_PAGE_NUMBER = re.compile(
    r"^[\s\-—–－·•]*(?:\d+|[ivxlcIVXLC]+|第\s*\d+\s*页(?:\s*[,，/]?\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+)[\s\-—–－·•]*$"
)
RE_LATIN_END = re.compile(r"[A-Za-z0-9]$")
RE_LATIN_START = re.compile(r"^[A-Za-z0-9]")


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
    raise ValueError(f"{path.name}: can convert {', '.join(SUFFIXES)} only")


def fix_chars(text: str) -> str:
    """Replace Kangxi radicals (U+2F00..U+2FDF), CJK radicals supplement (U+2E80..U+2EFF) and CJK compatibility
    ideographs (U+F900..U+FAFF) with the ordinary ideographs they stand for. Nothing else is normalised: full-width
    punctuation and the ideographic space stay as they are."""
    return "".join(unicodedata.normalize("NFKC", c) if "⺀" <= c <= "⿟" or "豈" <= c <= "﫿" else c for c in text)


# Word


def docx_to_text(path: Path) -> Conversion:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(str(path))
    lines: list[str] = []
    numbered = 0
    for el in document.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, document)
            if p.text.strip() and _numbered(p):
                numbered += 1
            lines.extend(p.text.split("\n"))  # a line break inside a paragraph is kept as a line break
        elif tag == "tbl":
            lines.extend(_row(c.text for c in row.cells) for row in Table(el, document).rows)
    warnings = []
    if numbered:
        warnings.append(
            f"{numbered} paragraphs use Word's automatic numbering; their numbers are not in the text, "
            "so a splitter will not see them"
        )
    return Conversion(fix_chars("\n".join(lines).rstrip("\n") + "\n"), warnings)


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
    seen: list[str] = []
    for c in cells:  # a merged cell is returned once per grid column it spans
        c = " ".join(c.split())
        if not seen or c != seen[-1]:
            seen.append(c)
    return "\t".join(seen)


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


def pdf_to_text(path: Path) -> Conversion:
    import pdfplumber

    warnings: list[str] = []
    lines: list[_Line] = []
    sizes: list[float] = []  # font sizes: the em, which a Chinese character's width equals
    page_width = page_height = 0.0
    with pdfplumber.open(str(path)) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            page_width, page_height = float(page.width), float(page.height)
            if not page.chars:
                warnings.append(f"page {pno} has no text layer (a scan?): it needs OCR, and is left out")
                continue
            sizes += [float(c["size"]) for c in page.chars]
            lines += _page_lines(page, pno, statistics.median(float(c["size"]) for c in page.chars))
    if not lines:
        return Conversion("", [*warnings, "no text found"])
    em = statistics.median(sizes)
    return Conversion(fix_chars(paragraphs(lines, em, page_width, page_height)), warnings)


def _page_lines(page, pno: int, em: float) -> list[_Line]:
    """The page's lines in reading order: tables as tab-separated rows; a two-column layout (as in gazettes) read
    column by column, band by band, where a band is the stretch between lines that cross the gutter."""
    out: list[_Line] = []
    tables = [t for t in page.find_tables() if len(t.rows) > 1 and len(t.columns) > 1]
    boxes = [t.bbox for t in tables]
    for t in tables:
        x0, top, x1, bottom = t.bbox
        rows = [_row(c or "" for c in r) for r in t.extract()]
        out += [_Line(pno, x0, x1, top + i * 1e-3, bottom, r, table=True) for i, r in enumerate(rows)]

    def lines_in(region, block: int, column: str) -> list[_Line]:
        found = []
        for ln in region.extract_text_lines(layout=False, strip=True, return_chars=False):
            mid = (ln["top"] + ln["bottom"]) / 2
            if any(b[1] <= mid <= b[3] and b[0] <= ln["x0"] <= b[2] for b in boxes):
                continue
            found.append(_Line(pno, ln["x0"], ln["x1"], ln["top"], ln["bottom"], ln["text"], False, block, column))
        return found

    gutter = _gutter(page.chars, float(page.width), em)
    if gutter is None:
        return out + lines_in(page, 0, "")
    width, height = float(page.width), float(page.height)
    # Bands: vertical stretches split at the lines that cross the gutter (a title over both columns).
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
        cuts += [max(cuts[-1], top - 0.5), min(height, bottom + 0.5)]
    cuts.append(height)
    block = 0
    for i, (top, bottom) in enumerate(zip(cuts, cuts[1:], strict=False)):
        if bottom - top < 1:
            continue
        if i % 2:  # a band of lines across the gutter
            out += lines_in(page.crop((0, top, width, bottom)), block, "")
            block += 1
        else:
            out += lines_in(page.crop((0, top, gutter, bottom)), block, "L")
            out += lines_in(page.crop((gutter, top, width, bottom)), block + 1, "R")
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
        return ln.top < page_height * 0.1 or ln.bottom > page_height * 0.9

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
