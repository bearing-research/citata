"""Turn a Word, PDF or HTML original into the plain text a splitter reads: one paragraph per line.

The splitters cut on line starts, so what matters is that every paragraph starts a line and no paragraph is broken
across lines. Word files carry their paragraphs; PDFs carry only positioned lines, so paragraphs are rebuilt from
the layout:

- a page set in two columns (as gazettes are) is read column by column, in bands split at lines that cross the
  gutter (a title or a passage over both columns); each column has its own margins, and so do odd and even pages
  where a bound book sets them differently;
- header or footer lines repeated on a third of the pages or more are dropped, and page numbers: a number that is
  the outermost line of its page and counts on from another page's, or stands apart from the text;
- a line starts a new paragraph when it is indented or centred (Chinese text indents every paragraph), when the
  line above stopped short of the right margin or ended an entry of a table of contents (dot leaders and a page
  number), or when the gap above it is wider than the usual line spacing;
  otherwise it continues the line above, joined without a space (a space only between two Latin letters or digits);
- words are told apart by a gap of 1.5 points on pages without Chinese, Japanese or Korean text (TeX sets English
  tightly; pdfplumber's usual 3 points run its words together) and of 3 points on pages with it;
- a word broken across lines with a hyphen (volatil- / ity) is joined again where the whole word occurs elsewhere in
  the text; otherwise the hyphen stays (long- / range);
- tables found by pdfplumber become one line per row, cells separated by tabs;
- Kangxi radicals and CJK compatibility ideographs, which some PDF fonts map to and which look like ordinary
  characters, are replaced by the ordinary ones.

The result is for a person to proofread before it is loaded: conversion is not exact, and what it could not do well
is listed in `warnings` (pages with no text layer need OCR first; Word paragraphs with automatic numbering lose the
number, which is not part of the text; Word elements whose text was not read, such as formulas, are named). A
Word file is read as it now stands: tracked insertions are in the text, tracked deletions are not. Footnotes, and
text of other documents printed on the same page (a gazette runs one document into the next), stay in the text; a
splitter's checks catch some of this, not all. Prefer the Word file where an issuer publishes both.

HTML pages carry their paragraphs as block elements (p, div, headings, list items, table rows); each becomes a line,
with runs of white space inside it (line ends in the source, non-breaking spaces) collapsed to one space, soft hyphens
removed, and a <br> kept as a line break; a <pre> keeps its line ends. Table rows become tab-separated lines, as from
Word. A page's own furniture (script, style, nav, forms, buttons, links styled as buttons, hidden elements, and a
header or footer outside any article, section or main element) is dropped. Where the text sits inside
the site's menus and listings, name the element that holds it (`root`, an id or a tag name); otherwise the page's
<main>, else its <body>, is read. A formula in MathML is written as its TeX (from `alttext` or a TeX annotation)
between \\( and \\), or \\[ and \\] where it is displayed, else as the characters it shows. Pages made by LaTeXML (arXiv's
HTML papers) get three more things: a footnote, which LaTeXML sets inside the sentence, goes on a line of its own
after its paragraph; the footnote marks in the text and a reference's "Cited by" back-links are left out.

With `headings` (HTML and PDF), headings are marked with Markdown's `#`, one per outline level, for the `headings`
splitter profile, and lines that would read as Markdown headings or code fences get a backslash in front. HTML takes
the levels from its <section> elements where it has them, else from the heading tags (see `_outline`); a PDF from
heading numbers and type styles (see `_pdf_headings`), which finds numbered headings and unnumbered ones set like the
first level, but not unnumbered lower ones. Needs the `convert` extra (`pdfplumber`, `python-docx`, `lxml`).
"""

from __future__ import annotations

import codecs
import re
import statistics
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SUFFIXES = (".docx", ".pdf", ".html", ".htm")

RE_PAGE_NUMBER = re.compile(
    r"^[\s\-—–－·•]*(?:\d+|[ivxlcIVXLC]+|第\s*\d+\s*页(?:\s*[,，/]?\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+)[\s\-—–－·•]*$"
)
# Word wrappers whose content is read as if they were not there: content controls, smart tags, custom XML,
# tracked insertions and moves (their text is in the document as it now reads), and inside a paragraph also
# hyperlinks and simple fields.
WRAPPERS = {"sdt", "sdtContent", "customXml", "smartTag", "ins", "moveTo"}
INLINE = WRAPPERS | {"hyperlink", "fldSimple"}
REMOVED = {"del", "moveFrom"}  # tracked deletions: no longer in the text
ROMAN = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
RE_WORDS = re.compile(r"[^\W\d_]{2}")  # two letters or ideographs together: words, not a number
RE_LATIN_END = re.compile(r"[A-Za-z0-9]$")
RE_LATIN_START = re.compile(r"^[A-Za-z0-9]")


class ConversionError(Exception):
    """The file could not be converted: not a format this module converts, or a damaged file."""


@dataclass
class Conversion:
    text: str
    warnings: list[str] = field(default_factory=list)


def convert(path: Path, root: str | None = None, headings: bool = False) -> Conversion:
    """`root` applies to HTML only: the id or tag name of the element that holds the text. `headings` (HTML and PDF)
    marks headings with Markdown's `#`, one per outline level, for the `headings` splitter profile."""
    suffix = path.suffix.lower()
    if root is not None and suffix not in (".html", ".htm"):
        raise ConversionError(f"{path.name}: a root element applies to HTML files only")
    if headings and suffix not in (".html", ".htm", ".pdf"):
        raise ConversionError(f"{path.name}: marking headings applies to HTML and PDF files only")
    if suffix == ".docx":
        return docx_to_text(path)
    if suffix == ".pdf":
        return pdf_to_text(path, headings)
    if suffix in (".html", ".htm"):
        return html_to_text(path, root, headings)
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
    from docx.opc.exceptions import PackageNotFoundError
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx.text.run import Run

    try:
        document = docx.Document(str(path))
    except PackageNotFoundError as e:  # not a zip file, or not found
        raise ConversionError(f"{path.name} is not a Word (.docx) file") from e
    # A zip without the parts, or broken XML in them (lxml's XMLSyntaxError is a SyntaxError).
    except (KeyError, zipfile.BadZipFile, SyntaxError) as e:
        raise ConversionError(f"{path.name} is a damaged Word file: {e}") from e
    numbered = 0
    skipped: set[str] = set()

    def inline(parent) -> str:
        """A paragraph's text, with what its inline wrappers hold (python-docx's `Paragraph.text` reads only the
        runs and hyperlinks directly under the paragraph)."""
        out = []
        for el in parent.iterchildren():
            tag = _tag(el)
            if not tag:
                continue
            if tag == "r":
                out.append(Run(el, document).text)
            elif tag in INLINE:
                out.append(inline(el))
            elif tag not in REMOVED and tag != "pPr" and "".join(el.itertext()).strip():
                skipped.add(tag)
        return "".join(out)

    def walk(parent) -> list[str]:
        """The lines of a body, a cell or a wrapper: one per paragraph and per table row."""
        nonlocal numbered
        lines: list[str] = []
        for el in parent.iterchildren():
            tag = _tag(el)
            if not tag:
                continue
            if tag == "p":
                text = inline(el)
                if text.strip() and _numbered(Paragraph(el, document)):
                    numbered += 1
                lines.extend(text.split("\n"))  # a line break inside a paragraph is kept as a line break
            elif tag == "tbl":
                for row in Table(el, document).rows:
                    cells, seen = [], set()
                    for c in row.cells:  # a merged cell is returned once per grid column it spans
                        if id(c._tc) not in seen:
                            seen.add(id(c._tc))
                            cells.append("\n".join(walk(c._tc)))  # a table inside a cell stays in the cell
                    lines.append(_row(cells))
            elif tag in WRAPPERS:  # content controls and other wrappers: read what is inside
                lines.extend(walk(el))
            elif tag not in ("sectPr", "tcPr", *REMOVED) and "".join(el.itertext()).strip():
                skipped.add(tag)
        return lines

    lines = walk(document.element.body)
    warnings = []
    if numbered:
        warnings.append(
            f"{numbered} paragraphs use Word's automatic numbering; their numbers are not in the text, "
            "so a splitter will not see them"
        )
    if skipped:
        warnings.append(f"text in Word elements that were not read: {', '.join(sorted(skipped))}")
    return _finish("\n".join(lines).rstrip("\n") + "\n", warnings)


def _tag(el) -> str:
    """An element's name without its namespace; "" for a comment or processing instruction."""
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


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


# HTML

HTML_BLOCK = {
    "address", "article", "aside", "blockquote", "body", "caption", "center", "dd", "details", "dialog", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "ol", "p", "pre",
    "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}  # fmt: skip
HTML_DROP = {
    "button", "footer", "form", "head", "header", "iframe", "input", "nav", "noscript", "object", "script", "select",
    "style", "svg", "template", "textarea", "title",
}  # fmt: skip
RE_SPACE = re.compile(r"[ \t\n\r\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+")  # not U+200B..D
RE_ZERO_WIDTH = re.compile(r"[\u00ad\u200b\ufeff]")  # soft hyphens too: Word puts them inside words
HTML_SECTIONING = {"article", "main", "section"}  # a <header> or <footer> inside one belongs to the text


RE_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
RE_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
# Labels that browsers read as a wider encoding (WHATWG Encoding Standard): pages that say gb2312 or iso-8859-1 are
# routinely written in GBK or Windows-1252, and the narrower codec would lose their characters.
CHARSET_ALIASES = {
    **dict.fromkeys(("gb2312", "gb_2312", "gb_2312-80", "gbk", "x-gbk", "csgb2312", "chinese", "iso-ir-58"), "gb18030"),
    **dict.fromkeys(("big5", "x-x-big5", "cn-big5", "csbig5", "big5-hkscs"), "big5hkscs"),
    **dict.fromkeys(("shift_jis", "shift-jis", "sjis", "x-sjis", "ms_kanji", "csshiftjis", "windows-31j"), "cp932"),
    **dict.fromkeys(("euc-kr", "ks_c_5601-1987", "korean", "cseuckr", "windows-949"), "cp949"),
    **dict.fromkeys(
        ("iso-8859-1", "iso8859-1", "iso_8859-1", "latin1", "l1", "cp819", "ibm819", "us-ascii", "ascii",
         "ansi_x3.4-1968", "windows-1252", "x-cp1252"),
        "cp1252",
    ),
}  # fmt: skip


def _decode(data: bytes, encoding: str, warnings: list[str]) -> str:
    try:
        return data.decode(encoding)
    except UnicodeDecodeError:
        text = data.decode(encoding, errors="replace")
        warnings.append(f"bytes that are not {encoding} were replaced with U+FFFD; check the page's encoding")
        return text


def _html_decode(data: bytes, warnings: list[str]) -> str:
    """A page's text: by its byte-order mark, else its <meta charset> (read as browsers read it), else UTF-8 if it
    decodes, else Windows-1252 (what browsers assume for a page that names no encoding). The server's Content-Type
    header is not kept with a saved file, so it cannot be consulted. Bytes that do not decode are replaced, and a
    warning says so."""
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be")):
        if data.startswith(bom):
            return _decode(data[len(bom) :], enc, warnings)
    m = RE_META_CHARSET.search(data[:4096])
    if m:
        label = m.group(1).decode("ascii").lower()
        enc = CHARSET_ALIASES.get(label, label)
        try:
            codecs.lookup(enc)
        except LookupError:
            pass  # an encoding Python does not know: fall back as if none were named
        else:
            return _decode(data, enc, warnings)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return _decode(data, "cp1252", warnings)


def html_to_text(path: Path, root: str | None = None, headings: bool = False) -> Conversion:
    import lxml.etree
    import lxml.html

    data = path.read_bytes()
    warnings: list[str] = []
    # lxml refuses a str that still declares an encoding (XHTML's <?xml ... encoding="utf-8"?>); it is decoded already
    text = RE_XML_DECLARATION.sub("", _html_decode(data, warnings), count=1)
    try:
        doc = lxml.html.document_fromstring(text)
    except (lxml.etree.ParserError, ValueError) as e:
        raise ConversionError(f"{path.name} is not an HTML file: {e}") from e
    if root is not None:
        found = doc.get_element_by_id(root, None)
        if found is None:
            hits = list(doc.iter(root)) if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", root) else []
            if len(hits) != 1:
                raise ConversionError(f"{path.name}: no element with id {root!r} and not one <{root}> element")
            found = hits[0]
        start = found
    else:
        mains = list(doc.iter("main"))
        body = doc.find("body")
        start = mains[0] if len(mains) == 1 else body if body is not None else doc
    skipped: set[str] = set()
    lines: list[str] = []
    buf: list[str] = []
    notes: list[str] = []  # LaTeXML footnotes met inside the current block, written after it
    collapsing = 0  # inside a table cell, heading or footnote being written on one line

    def flush(pre: bool = False) -> None:
        raw = RE_ZERO_WIDTH.sub("", "".join(buf))
        buf.clear()
        for part in raw.split("\n") if pre else (raw,):  # <pre> keeps its line ends
            text = RE_SPACE.sub(" ", part).strip()
            if text:
                lines.append(_escape(text) if headings else text)

    def emit_notes() -> None:
        if collapsing:  # a footnote in a table cell goes after the row, not into the next cell
            return
        lines.extend(_escape(n) if headings else n for n in notes)
        notes.clear()

    def page_furniture(el) -> bool:
        """A <header> or <footer> of the page, not one inside an article, section or main element."""
        return not any(a.tag in HTML_SECTIONING for a in el.iterancestors())

    def dropped(el) -> bool:
        if el.tag in ("header", "footer"):
            return page_furniture(el)
        if el.tag in HTML_DROP or el.get("hidden") is not None or el.get("aria-hidden") == "true":
            return True
        classes = (el.get("class") or "").split()
        if el.get("role") == "button" or "btn" in classes or LATEXML_DROP.intersection(classes):
            return True
        style = (el.get("style") or "").replace(" ", "").lower()
        return "display:none" in style

    def one_line(el) -> str:
        """An element's text on one line, its blocks joined by spaces (a table cell, a heading, a footnote)."""
        nonlocal lines, collapsing
        outer, lines = lines, []
        held, buf[:] = buf[:], []
        collapsing += 1
        if el.text:
            buf.append(el.text)
        walk(el)
        flush()
        collapsing -= 1
        inner, lines = lines, outer
        buf[:] = held
        return " ".join(_unescape(t) for t in inner) if headings else " ".join(inner)

    def walk(el) -> None:
        for child in el:
            if not isinstance(child.tag, str):  # a comment or processing instruction; its tail is text
                if child.tail:
                    buf.append(child.tail)
                continue
            classes = (child.get("class") or "").split()
            if dropped(child):
                pass
            elif "ltx_note_outer" in classes:  # LaTeXML sets a footnote inside the sentence; it goes after the block
                note = one_line(child)
                if note:
                    notes.append(note)
            elif child.tag == "br":
                flush()
            elif child.tag == "math":
                tex = _math_text(child)
                if tex:
                    buf.append(tex)
                else:
                    skipped.add("math")
            elif child.tag in ("img", "canvas", "video", "audio"):
                if child.tag != "img" or child.get("alt"):
                    skipped.add(child.tag)
            elif child in levels and not collapsing:
                flush()
                emit_notes()
                title = one_line(child)
                if title:
                    lines.append(f"{'#' * levels[child]} {title}")
                emit_notes()
            elif child.tag == "tr":
                flush()
                emit_notes()
                cells = [
                    one_line(c) for c in child if isinstance(c.tag, str) and c.tag in ("td", "th") and not dropped(c)
                ]
                if any(cells):
                    if any("ltx_equation" in (a.get("class") or "") for a in child.iterancestors("table")):
                        row = " ".join(c for c in cells if c)  # a displayed equation and its number
                    else:
                        row = _row(cells)
                    lines.append(_escape(row) if headings else row)
                emit_notes()
            elif child.tag == "pre":
                flush()
                emit_notes()
                if child.text:
                    buf.append(child.text)
                walk(child)
                flush(pre=True)
                emit_notes()
            elif child.tag in HTML_BLOCK:
                flush()
                emit_notes()
                if child.text:
                    buf.append(child.text)
                walk(child)
                flush()
                emit_notes()
            else:
                if child.text:
                    buf.append(child.text)
                walk(child)
                if "ltx_tag_note" in classes:  # a footnote's number, set apart from its text
                    buf.append(" ")
            if child.tail:
                buf.append(child.tail)

    levels = _outline(start, dropped) if headings else {}
    if start.text:
        buf.append(start.text)
    walk(start)
    flush()
    emit_notes()
    if skipped:
        warnings.append(f"content that is not text was left out: {', '.join(sorted(skipped))}")
    return _finish("\n".join(lines) + "\n" if lines else "", warnings)


# LaTeXML's marks and links that are not the paper's text: a footnote's number in the sentence (the note itself keeps
# its number) and a reference's "Cited by: §1" back-links.
LATEXML_DROP = {"ltx_note_mark", "ltx_bib_cited"}
RE_MARKDOWN_START = re.compile(r"^(#{1,6}(?:[ \t]|$)|[ \t]*(?:```|~~~))")  # as the headings splitter reads them


def _escape(line: str) -> str:
    """A line that is not a heading but would read as one in Markdown (`# x`), or as a code fence, gets a backslash
    in front, as Markdown escapes it."""
    return "\\" + line if RE_MARKDOWN_START.match(line) else line


def _unescape(line: str) -> str:
    return line[1:] if line.startswith("\\") and RE_MARKDOWN_START.match(line[1:]) else line


def _math_text(el) -> str:
    """A MathML formula as text: its TeX (LaTeXML and MathJax keep it in `alttext` or a TeX annotation) between
    \\( and \\), or \\[ and \\] where it is displayed (`display="block"`, or a row of LaTeXML's equation tables),
    without the `\\displaystyle` that LaTeXML puts in front of displayed equations; else the characters the MathML
    shows. Dollar signs would read the same as a price in the text."""
    tex = el.get("alttext")
    if not tex:
        tex = next((a.text for a in el.iter("annotation") if a.get("encoding") == "application/x-tex" and a.text), "")
    tex = " ".join(re.sub(r"^\s*\\displaystyle\s*", "", tex or "").split())
    if not tex:  # the characters shown, not those of an annotation (Content MathML, another encoding)

        def shown_text(x) -> str:
            if x.tag in ("annotation", "annotation-xml"):
                return ""
            return (x.text or "") + "".join(shown_text(c) + (c.tail or "") for c in x if isinstance(c.tag, str))

        return " ".join(shown_text(el).split())
    shown = el.get("display") == "block" or any(
        "ltx_equation" in (t.get("class") or "") for t in el.iterancestors("table")
    )
    return f"\\[{tex}\\]" if shown else f"\\({tex}\\)"


def _outline(start, dropped) -> dict:
    """The outline level of each heading element under `start` that opens a part of the text.

    Where the text is cut into <section> elements with headings (as LaTeXML's papers and most generated pages
    are), the first heading inside a section, and in none of its inner sections, is that section's title, and its
    level is how many titled sections it sits in (a wrapper section without a heading of its own does not count);
    other headings in a section (LaTeXML's theorem and proof labels) stay text. Headings outside any section are
    level 1 if they sit directly in the root or in one of its blocks (an abstract), else text. Without titled
    sections, the heading tags give the level, counted among the tags the page uses (h2 and h4 alone become 1
    and 2). Either way a lone <h1> before every other heading is the document's title: it stays a plain line, so
    the parts under it do not all carry it in their paths. Headings in what the conversion drops (menus, hidden
    elements) or in a table cell do not count; levels stop at 6, Markdown's deepest."""

    def kept(el) -> bool:
        for a in (el, *el.iterancestors()):
            if a is start:
                return True
            if dropped(a) or a.tag in ("td", "th"):
                return False
        return True

    def sections_around(el) -> list:
        """The <section> elements an element sits in, innermost first, up to the root."""
        out = []
        for a in el.iterancestors():
            if a is start:
                break
            if a.tag == "section":
                out.append(a)
        return out

    heads = [h for h in start.iter("h1", "h2", "h3", "h4", "h5", "h6") if h is not start and kept(h)]
    h1 = [h for h in heads if h.tag == "h1"]
    title = h1[0] if len(h1) == 1 and heads[0] is h1[0] else None
    heads = [h for h in heads if h is not title]
    titles: dict = {}  # section -> its title heading
    for h in heads:
        around = sections_around(h)
        if around and around[0] not in titles:
            titles[around[0]] = h
    if not titles:
        used = sorted({int(h.tag[1]) for h in heads})
        return {h: min(used.index(int(h.tag[1])) + 1, 6) for h in heads}
    levels: dict = {}
    for h in heads:
        around = sections_around(h)
        if not around:
            parent = h.getparent()
            if parent is start or parent.getparent() is start:
                levels[h] = 1
        elif titles.get(around[0]) is h:
            levels[h] = min(sum(1 for sec in around if sec in titles), 6)
    return levels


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
    size: float = 0.0  # the font size most of its characters have; 0 for a table row
    font: str = ""  # the font most of its characters are set in, without a subset's prefix (ABCDEF+)


def pdf_to_text(path: Path, headings: bool = False) -> Conversion:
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
    return _finish(paragraphs(lines, em, page_width, page_height, headings), warnings)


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
    # pdfplumber puts a space where characters are further apart than the tolerance. Its 3 points join the words
    # of tightly set English (TeX's justified lines). Chinese text has no spaces to find: unless nine in ten of a
    # page's letters are Latin (digits and signs, as in a table of figures, do not count), the 3 points are kept,
    # so justified or letter-spaced Chinese does not come apart.
    cjk = sum(1 for c in page.chars if RE_CJK.match(c["text"]))
    latin = sum(1 for c in page.chars if "A" <= c["text"] <= "z" and c["text"].isalpha())
    tolerance = 1.5 if latin and cjk < 0.1 * (cjk + latin) else 3
    # Digits set in a Latin font can sit a third of a character lower than the Chinese around them. pdfplumber's 3
    # points would make a line of their own of them, and 比例达到80%以上 would lose its number to the next line.
    same_line = max(3, 0.35 * em)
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

        for ln in page.filter(inside).extract_text_lines(
            layout=False, strip=True, x_tolerance=tolerance, y_tolerance=same_line
        ):
            mid = (ln["top"] + ln["bottom"]) / 2
            if any(b[1] <= mid <= b[3] and b[0] <= ln["x0"] <= b[2] for b in boxes):
                continue
            chars = [c for c in ln["chars"] if c["text"].strip()] or ln["chars"]
            size = statistics.median(float(c["size"]) for c in chars)
            font = Counter(str(c.get("fontname", "")).split("+")[-1] for c in chars).most_common(1)[0][0]
            out.append(
                _Line(
                    pno, ln["x0"], ln["x1"], ln["top"], ln["bottom"], ln["text"], False, block, column, height,
                    size=size, font=font,
                )
            )  # fmt: skip
    return out


def _regions(page, width: float, height: float, em: float) -> list[tuple[int, str, float, float, float, float]]:
    """Regions of the page in reading order: the whole page, or for two columns, bands across the page cut at the
    lines that cross the gutter (a title over both columns), each band between them split into left and right."""
    gutter = _gutter(page.chars, width, em)
    if gutter is None:
        return [(0, "", 0.0, 0.0, width + 1, height + 1)]
    spans = _crossing(_runs(page.chars, em), gutter, em)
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


def _runs(chars: list[dict], em: float) -> list[tuple[float, float, float, float]]:
    """Unbroken stretches of text (x0, x1, top, bottom): the characters of one line with no gap between them wider
    than 0.4 em. Words of a sentence run on; two columns' lines, a gutter apart, do not."""
    marks = sorted((c for c in chars if c["text"].strip()), key=lambda c: (c["top"] + c["bottom"]) / 2)
    rows: list[list[dict]] = []
    for c in marks:
        if rows and (c["top"] + c["bottom"]) / 2 - (rows[-1][0]["top"] + rows[-1][0]["bottom"]) / 2 <= 0.35 * em:
            rows[-1].append(c)
        else:
            rows.append([c])
    runs: list[tuple[float, float, float, float]] = []
    for row in rows:
        row.sort(key=lambda c: c["x0"])
        x0, x1, top, bottom = row[0]["x0"], row[0]["x1"], row[0]["top"], row[0]["bottom"]
        for c in row[1:]:
            if c["x0"] - x1 < 0.4 * em:
                x1, top, bottom = max(x1, c["x1"]), min(top, c["top"]), max(bottom, c["bottom"])
            else:
                runs.append((x0, x1, top, bottom))
                x0, x1, top, bottom = c["x0"], c["x1"], c["top"], c["bottom"]
        runs.append((x0, x1, top, bottom))
    return runs


def _crossing(runs: list[tuple[float, float, float, float]], gutter: float, em: float) -> list[list[float]]:
    """The heights (top, bottom) at which lines cross the gutter, such as a title set over both columns. A line
    crosses only if it reaches well into both sides (not where a character is set a little out of its column)."""
    reach = 0.25 * em
    spans: list[list[float]] = []
    for top, bottom in sorted((r[2], r[3]) for r in runs if r[0] < gutter - reach and r[1] > gutter + reach):
        if spans and top <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], bottom)
        else:
            spans.append([top, bottom])
    return spans


def _gutter(chars: list[dict], width: float, em: float) -> float | None:
    """The x of the gap between two columns, or None for a single column: a stretch in the middle third of the
    page, at least one em wide, that the fewest lines cross, at most half of them (titles and whole passages over
    both columns do), where the lines that do not cross it have at least a quarter of their characters on each
    side. In a single column a line that does not reach across has nothing on the far side."""
    if len(chars) < 200:
        return None
    runs = _runs(chars, em)
    cover = [0] * (int(width) + 2)
    for x0, x1, _, _ in runs:
        for x in range(max(0, int(x0)), min(len(cover), int(x1) + 1)):
            cover[x] += 1
    lo, hi = int(width / 3), int(2 * width / 3)
    # The two halves' lines are counted apart: the columns' lines need not stand at the same heights.
    lines = max(sum(1 for r in runs if r[0] < width / 2), sum(1 for r in runs if r[1] > width / 2))
    fewest = min(cover[lo:hi])
    if fewest > 0.5 * lines:
        return None
    for allow in (0, 1):  # then with one line more: a character set a little out of its column
        stretches: list[tuple[int, int]] = []
        x = lo
        while x < hi:
            if cover[x] <= fewest + allow:
                start = x
                while x < hi and cover[x] <= fewest + allow:
                    x += 1
                if x - start >= em:
                    stretches.append((start, x))
            x += 1
        # Short lines leave other stretches as empty as the gutter: the gutter is the one nearest the middle
        # that has a column on each side.
        for start, end in sorted(stretches, key=lambda s: abs((s[0] + s[1]) / 2 - width / 2)):
            g = (start + end) / 2
            spans = _crossing(runs, g, em)
            columns = [
                c
                for c in chars
                if not any(top - 1 <= (c["top"] + c["bottom"]) / 2 <= bottom + 1 for top, bottom in spans)
            ]
            left = sum(1 for c in columns if c["x1"] <= g)
            if len(columns) >= 100 and min(left, len(columns) - left) >= 0.25 * len(columns):
                return g
    return None


def paragraphs(lines: list[_Line], em: float, page_width: float, page_height: float, headings: bool = False) -> str:
    """Rebuild paragraphs from positioned lines (see the module's docstring); one paragraph per output line. With
    `headings`, numbered headings and those set like them are marked with Markdown's `#` (see `_pdf_headings`)."""
    lines = sorted(lines, key=lambda ln: (ln.page, ln.block, ln.top, ln.x0))
    lines = _drop_furniture(lines, page_height, _line_gap([ln for ln in lines if not ln.table], em))
    text_lines = [ln for ln in lines if not ln.table]
    if not lines:
        return ""
    margins = _margins(text_lines, em)
    gap = _line_gap(text_lines, em)
    paras: list[list[_Line]] = []
    texts: list[str] = []
    prev: _Line | None = None
    for ln in lines:
        if ln.table or prev is None or prev.table or _starts_paragraph(ln, prev, margins, em, gap):
            paras.append([ln])
            texts.append(ln.text)
        else:
            if RE_LATIN_END.search(texts[-1]) and RE_LATIN_START.match(ln.text):
                sep = " "
            elif RE_HYPHEN_END.search(texts[-1]) and RE_LOWER_START.match(ln.text):
                sep = HYPHEN_JOIN  # decided below, once every word of the text is known
            else:
                sep = ""
            texts[-1] += sep + ln.text
            paras[-1].append(ln)
        prev = ln
    texts = _dehyphenate(texts)
    if headings:
        levels, wrapped = _pdf_headings(paras, texts, em)
        out = []
        for i, t in enumerate(texts):
            if i in wrapped:  # the second line of the heading above
                out[-1] += " " + t
            else:
                out.append(f"{'#' * levels[i]} {t}" if i in levels else _escape(t))
        texts = out
    return "\n".join(texts) + "\n"


HYPHEN_JOIN = "\x00"  # where a line ended with a hyphen and the next began in lower case
RE_HYPHEN_END = re.compile(r"[A-Za-z]-$")
RE_LOWER_START = re.compile(r"^[a-z]")
RE_HYPHENATED = re.compile(r"([A-Za-z]+)-\x00([a-z]+)")
RE_LATIN_WORD = re.compile(r"[A-Za-z]+")


def _dehyphenate(texts: list[str]) -> list[str]:
    """A word broken at a line end (volatil- / ity) is joined again where the whole word occurs elsewhere in the
    text and the hyphenated form does not (long- / range stays long-range, and so does re- / cover where re-cover
    occurs too). English typesetting breaks words; a hyphen it cannot tell from a word's own is kept. Only text
    away from the broken words counts as elsewhere."""
    if not any(HYPHEN_JOIN in t for t in texts):
        return texts
    away = " ".join(RE_HYPHENATED.sub(" ", t) for t in texts)
    words = {w.lower() for w in RE_LATIN_WORD.findall(away)}
    hyphenated = {w.lower() for w in RE_HYPHENATED_WORD.findall(away)}

    def join(m: re.Match) -> str:
        whole, broken = m.group(1) + m.group(2), f"{m.group(1)}-{m.group(2)}"
        return whole if whole.lower() in words and broken.lower() not in hyphenated else broken

    return [RE_HYPHENATED.sub(join, t).replace(HYPHEN_JOIN, "") for t in texts]


RE_HYPHENATED_WORD = re.compile(r"[A-Za-z]+-[A-Za-z]+")
RE_CJK = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uff00-\uffef]")
# A numbered heading: 3, 3.2, 3.2.1, A, A.1, II (with "Appendix" or a trailing full stop allowed), then a title
# that starts with a letter.
RE_HEADING_NUMBER = re.compile(
    r"^(?:(?:Appendix|APPENDIX)\s+)?(?P<num>\d{1,2}(?:\.\d{1,2})*|[A-Z](?:\.\d{1,2})*|[IVX]{1,5})\.?\s+(?P<title>[^\W\d_].*)$"
)
RE_TITLE_START = re.compile(r"[^\W\d_a-z]")  # a capital, or a letter of a script without case
RE_LEADER_END = re.compile(r"(?:[.…·]\s*){4,}\d+\s*$")  # dot leaders and a page number at the end
RE_CONTENTS_ENTRY = re.compile(r"(?:\.\s*){3,}\d*$|\s\d{1,3}$")  # dot leaders, or a page number at the end


def _heading_number(num: str, roman: bool) -> tuple:
    """3.2.1 as (3, 2, 1); A.1 as ('A', 1); II as 2 where the headings are numbered in Roman numerals."""
    if roman and re.fullmatch(r"[IVX]+", num):
        return (_roman(num),)
    return tuple(int(x) if x.isdigit() else x for x in num.split("."))


def _roman(num: str) -> int:
    values = [ROMAN[c] for c in num.lower()]
    return sum(-v if v < nxt else v for v, nxt in zip(values, [*values[1:], 0], strict=True))


def _follows(prev: tuple, cur: tuple) -> bool:
    """Whether a heading numbered `cur` can come after one numbered `prev`: the next or second next at some level
    (3.2 after 3.1, 4 after 3.2.1), the first one below (3.2.1 after 3.2), the first one below a heading that was
    not found, one level down only (4.1 after 3.2, not 4.1.1 after 3), or the first appendix (A, A.1)."""
    if cur in ((*prev, 1), (*prev, "A")):
        return True
    if len(cur) > 1 and cur[-1] in (1, "A") and _follows_at_level(prev, cur[:-1]):  # one heading above it missed
        return True
    return _follows_at_level(prev, cur)


def _follows_at_level(prev: tuple, cur: tuple) -> bool:
    """Whether `cur` is the first one below `prev`, the next or second next at its own level, or the first
    appendix: `_follows` without a missing heading."""
    if cur in ((*prev, 1), (*prev, "A")):
        return True
    k = len(cur) - 1  # the next one at cur's level: the same parent, and one or two further on
    if k < len(prev) and cur[:k] == prev[:k]:
        a, b = prev[k], cur[k]
        if isinstance(a, int) and isinstance(b, int):
            step = b - a
        elif isinstance(a, str) and isinstance(b, str):
            step = ord(b) - ord(a)
        else:
            step = 0
        if 1 <= step <= 2:
            return True
    return isinstance(prev[0], int) and cur in (("A",), ("A", 1))


def _pdf_headings(paras: list[list[_Line]], texts: list[str], em: float) -> tuple[dict[int, int], set[int]]:
    """Which paragraphs are headings, and their outline level; and which paragraphs are the wrapped last line of the
    heading above (set in its style right below it, not numbered itself), to be joined to it.

    A heading is a paragraph of up to three lines, not a table row, set in another size or font than the text (a
    larger size, bold, small capitals). A numbered one (3, 3.2.1, A.1, II) has the level its number has parts (up to 6; under Roman numerals, a capital
    letter is a subsection, as IEEE numbers them).
    The numbered candidates kept are the longest run in which each follows the one before (3.2 after 3.1 or 3, 4
    after 3.2.1, A after any number; one number may be missing), so a stray number (a line of a formula, a table
    of contents) does not interrupt the outline; an entry of a table of contents (dot leaders or a page number at
    the end, next to other such entries) is never one. The style most numbered headings of a level share is that
    level's style: a numbered heading set otherwise is text, and an unnumbered one (Abstract, References) is a
    heading of the first level if it shares that level's style, is short, has a word in it, and does not end with
    a full stop. Run-in headings (a bold first word of a paragraph) stay text.
    """
    body = Counter((round(ln.size * 2) / 2, ln.font) for ls in paras for ln in ls if not ln.table).most_common(1)

    def style(i: int) -> tuple[float, str] | None:
        ls = paras[i]
        if ls[0].table or len(ls) > 3 or len(texts[i]) > 200:
            return None
        st = Counter((round(ln.size * 2) / 2, ln.font) for ln in ls).most_common(1)[0][0]
        if body and (st == body[0][0] or st[0] < body[0][0][0]):  # the text's own style, or smaller (a formula)
            return None
        return st

    styles = {i: st for i in range(len(paras)) if (st := style(i)) is not None}
    found: dict[int, str] = {}
    appendix: set[int] = set()  # "Appendix A": never a lettered subsection
    for i in styles:
        m = RE_HEADING_NUMBER.match(texts[i])
        if not m or not RE_TITLE_START.match(m.group("title")) or not RE_WORDS.search(m.group("title")):
            continue
        contents = [RE_CONTENTS_ENTRY.search(texts[j]) and RE_HEADING_NUMBER.match(texts[j]) for j in (i - 1, i + 1)
                    if 0 <= j < len(texts)]  # fmt: skip
        if RE_CONTENTS_ENTRY.search(texts[i]) and any(contents):
            continue
        found[i] = m.group("num")
        if texts[i].lstrip().lower().startswith("appendix"):
            appendix.add(i)
    roman = any(n in ("II", "III", "IV") for n in found.values())  # else I, V and X are letters
    numbered: dict[int, tuple] = {}
    section: int | None = None  # under Roman numerals (IEEE), A and B are the subsections of the last one
    for i in sorted(found):
        num = _heading_number(found[i], roman)
        if roman and isinstance(num[0], int):
            section = num[0]
        elif roman and section is not None and len(num) == 1 and i not in appendix:
            num = (section, num[0])
        numbered[i] = num
    by_depth: dict[int, Counter] = {}
    for i, num in numbered.items():
        by_depth.setdefault(len(num), Counter())[styles[i]] += 1
    # a level's style: the largest one that at least two of its numbers share (a numbered list or the references
    # in italics may outnumber the headings, but are set no larger than the text), else its only one
    level_style = {
        d: max((st for st, n in c.items() if n >= 2 or len(c) == 1), key=lambda st: (st[0], c[st]), default=None)
        for d, c in by_depth.items()
    }
    fits = [i for i in sorted(numbered) if level_style[len(numbered[i])] == styles[i]]
    # the longest run of numbers that follow one another (a longest path; headings are few)
    best: dict[int, tuple[int, int | None]] = {}
    for k, i in enumerate(fits):
        best[i] = (1, None)
        for j in fits[:k]:
            if best[j][0] + 1 > best[i][0] and _follows(numbered[j], numbered[i]):
                best[i] = (best[j][0] + 1, j)
    levels: dict[int, int] = {}
    at = max(best, key=lambda i: (best[i][0], -i), default=None)
    while at is not None:
        levels[at] = min(len(numbered[at]), 6)
        at = best[at][1]
    for i in styles:
        text = texts[i].strip()
        if (
            i not in numbered
            and styles[i] == level_style.get(1)
            and (i - 1 not in levels or styles.get(i - 1) != styles[i])  # not a heading's wrapped line
            and RE_TITLE_START.match(text)
            and len(text.split()) <= 6
            and RE_WORDS.search(text)
            and not text.endswith(".")
            and not RE_CONTENTS_ENTRY.search(text)
        ):
            levels[i] = 1
    wrapped = {
        i + 1
        for i in levels
        if i + 1 not in levels
        and styles.get(i + 1) == styles[i]
        and len(paras[i]) + len(paras[i + 1]) <= 3
        and paras[i + 1][0].page == paras[i][-1].page
        and not RE_HEADING_NUMBER.match(texts[i + 1])
    }
    return levels, wrapped


def _line_gap(text_lines: list[_Line], em: float) -> float:
    """The usual space between one line and the next."""
    gaps = [
        b.top - a.bottom
        for a, b in zip(text_lines, text_lines[1:], strict=False)
        if (a.page, a.block) == (b.page, b.block)
    ]
    return statistics.median([g for g in gaps if g > 0] or [em])


def _margins(text_lines: list[_Line], em: float) -> dict[tuple[int, str], tuple[float, float]]:
    """Left and right edge of the text block, for each page's parity and column. A bound book's odd and even pages
    have different margins; they are measured apart only where both have enough lines to measure and do differ,
    otherwise all pages share one pair (a short last page says little about where its margins are)."""
    out = {}
    for col in {ln.column for ln in text_lines}:
        xs = [ln for ln in text_lines if ln.column == col]
        whole = (_edge([ln.x0 for ln in xs], min), _edge([ln.x1 for ln in xs], max))
        sides = [[ln for ln in xs if ln.page % 2 == parity] for parity in (0, 1)]
        own = [
            (_edge([ln.x0 for ln in side], min), _edge([ln.x1 for ln in side], max)) if side else whole
            for side in sides
        ]
        apart = min(len(side) for side in sides) >= 8 and (
            abs(own[0][0] - own[1][0]) > 0.5 * em or abs(own[0][1] - own[1][1]) > 0.5 * em
        )
        for parity in (0, 1):
            out[parity, col] = own[parity] if apart else whole
    return out


def _edge(values: list[float], pick) -> float:
    """The text block's left (pick=min) or right (pick=max) edge: the outermost position that at least 5% of lines
    share. Not the most common one: in a short document most paragraphs may be a single, indented line."""
    counts = Counter(round(v) for v in values)
    common = [v for v, n in counts.items() if n >= max(2, 0.05 * len(values))]
    return float(pick(common or [counts.most_common(1)[0][0]]))


def _starts_paragraph(ln: _Line, prev: _Line, margins: dict, em: float, gap: float) -> bool:
    left, _ = margins[ln.page % 2, ln.column]
    _, p_right = margins[prev.page % 2, prev.column]
    if ln.x0 > left + 0.5 * em:  # indented or centred
        return True
    if prev.x1 < p_right - 1.5 * em:  # the line above stopped short: its paragraph ended
        return True
    if RE_LEADER_END.search(prev.text):  # an entry of a table of contents, set out to the right margin
        return True
    return (ln.page, ln.block) == (prev.page, prev.block) and ln.top - prev.bottom > 1.8 * gap


def _drop_furniture(lines: list[_Line], page_height: float, gap: float) -> list[_Line]:
    """Drop running headers and footers and page numbers, from the top and bottom tenth of each page. A header or
    footer is a line of words whose text (digits ignored) recurs on at least a third of the pages (odd and even
    pages often carry different ones). With ordinary margins the first and last lines of the text are in those
    tenths too, and one may be a number, so a page number must also be the outermost line there, and either
    count on from another page's (page 7 carries the number one more than page 6) or stand apart from the text,
    further from it than its lines are from each other."""
    pages = len({ln.page for ln in lines})

    def at_top(ln: _Line) -> bool:
        return ln.top < (ln.page_height or page_height) * 0.1  # pages may differ in size (a landscape annex)

    def edge(ln: _Line) -> bool:
        return not ln.table and (at_top(ln) or ln.bottom > (ln.page_height or page_height) * 0.9)

    def key(ln: _Line) -> str:
        return re.sub(r"\d+", "#", "".join(ln.text.split()))

    recurring = Counter(k for k, _ in {(key(ln), ln.page) for ln in lines if edge(ln)})

    def repeats(ln: _Line) -> bool:
        return pages >= 3 and recurring[key(ln)] >= max(2, pages / 3)

    headers = {id(ln) for ln in lines if edge(ln) and repeats(ln) and RE_WORDS.search(ln.text)}
    body: dict[int, list[_Line]] = {}  # each page's lines, headers and footers aside
    for ln in lines:
        if id(ln) not in headers:
            body.setdefault(ln.page, []).append(ln)

    def space(ln: _Line) -> tuple[bool, float | None]:
        """Whether the line is the outermost of its page, and how far the nearest line on the text's side is."""
        others = [o for o in body[ln.page] if o is not ln]
        if at_top(ln):
            return all(o.top >= ln.top for o in others), min((o.top - ln.bottom for o in others), default=None)
        return all(o.bottom <= ln.bottom for o in others), min((ln.top - o.bottom for o in others), default=None)

    numbers = [
        ln
        for ln in lines
        if edge(ln) and id(ln) not in headers and (RE_PAGE_NUMBER.match(ln.text) or repeats(ln)) and space(ln)[0]
    ]
    offsets = Counter(n - ln.page for ln in numbers if (n := _page_number(ln.text)) is not None)
    dropped = set(headers)
    for ln in numbers:
        n = _page_number(ln.text)
        between = space(ln)[1]
        if n is None or offsets[n - ln.page] > 1 or between is None or between > 1.5 * gap:
            dropped.add(id(ln))
    return [ln for ln in lines if id(ln) not in dropped]


def _page_number(text: str) -> int | None:
    """The number a page-number line gives its page (the first, in 第3页 共10页), or None if it has none. Digits
    of any width count; so do Roman numerals."""
    m = re.search(r"\d+", text)
    if m:
        return int(m.group())
    roman = "".join(c for c in text.lower() if c in ROMAN)
    if not roman or not RE_PAGE_NUMBER.match(text):
        return None
    values = [ROMAN[c] for c in roman]
    return sum(-v if v < nxt else v for v, nxt in zip(values, [*values[1:], 0], strict=True))
