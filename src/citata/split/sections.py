"""Codified law in numbered sections: one chapter per file, sections numbered under the chapter with gaps.

Statutes, administrative rules and local codes are cut into chapters of sections whose numbers extend the chapter's
(chapter 16.04: sections 16.04.010, 16.04.020, 16.04.150; chapter 51-50: sections 51-50-001, 51-50-0107,
51-50-480000). Numbers are left free when a code is drafted and sections are repealed later, so a chapter's
sections rise but skip: the decimal profile's 1..N check would refuse every one.

The file's first line that starts with a number, or with "Chapter" and a number, names the chapter; everything up to
it is front matter. A section is a line that starts with the chapter's number, a "." or "-", and the section's own
part (digits, then an optional letter, then optionally "." and digits), optionally after a short prefix (§, Sec.,
Section, or an abbreviation in capitals such as WAC or K.C.C.), followed by a space or the end of the line, with or
without a full stop. The section runs to the next section or heading. Its path is its full number (16.04.010); its
label is the line up to the end of the number, prefix included, so a renumbered section keeps the same wording.

A line of at most 120 characters that starts with Part, Article, Subchapter or Division and a number (in capitals or
not), followed by nothing, a dash, or a title starting with a capital or digit, is a heading inside the chapter (so a
wrapped sentence "Article 3 of the model code" stays in its section); the chapter's title (the rest of its line, and the lines after it up to the first section, apart from a
"Sections:" line) and the current heading make the heading path.

Codes print a list of the chapter's sections before the text. When the first section's number occurs again further
on, everything from its first line up to its second is that list: it is kept with the chapter's heading, not stored
as provisions, and must name the same sections in the same order as the text.

Checks: sections rise (by their parts in order; a part's digits are compared as decimals where any part in the
chapter is written with a leading zero, as 51-50-0107 and 16.04.010 are, else as whole numbers), no section number
repeats, a heading is followed by a section, and the list, where there is one, matches the text.

Pinpoint: a decimal subsection inside a section (107.2.9, as administrative rules quote the model code they amend),
from its line to the next line that starts with a decimal number.
"""

from __future__ import annotations

import re

from citata.split import Segment, lines_with_ends

NUM = r"\d+[A-Za-z]?(?:[.-]\d+[A-Za-z]?)*"
RE_CHAPTER = re.compile(rf"^[ \t]*(?:chapter[ \t]+)?({NUM})(?=[ \t.]|$)(.*)$", re.IGNORECASE)
PREFIX = r"(?:§+[ \t]*|(?:Sec\.|Section|SECTION)[ \t]+|[A-Z](?:[A-Z.]{0,6}[A-Z.])?[ \t]+)?"
RE_HEADING = re.compile(
    r"^[ \t]*(?:Part|PART|Article|ARTICLE|Subchapter|SUBCHAPTER|Division|DIVISION)[ \t]+(?:\d+[A-Z]?|[IVXLC]+)"
    r"[.:]?(?:[ \t]*$|[ \t]*[-\u2013\u2014][ \t]*\S|[ \t]+[A-Z0-9(])"
)
HEADING_MAX = 120  # a longer line is a sentence that happens to start with "Article 3", not a heading
RE_SUBSECTION = re.compile(r"^[ \t]*(\d+(?:\.\d+)+)(?=[ \t]|$)")
RE_SECTIONS_LABEL = re.compile(r"^[ \t]*sections:?[ \t]*$", re.IGNORECASE)


class SectionsProfile:
    name = "sections"

    def _chapter(self, lines: list[str]) -> tuple[int, str, str] | None:
        """(line index, chapter number, rest of the line) of the chapter line; None if there is none."""
        for i, ln in enumerate(lines):
            m = RE_CHAPTER.match(ln.rstrip("\n"))
            if m:
                return i, m.group(1), m.group(2).strip(" \t.")
        return None

    def _section_re(self, chapter: str) -> re.Pattern[str]:
        return re.compile(
            rf"^[ \t]*{PREFIX}({re.escape(chapter)}[.-](\d+[A-Za-z]?(?:\.\d+)?))\.?(?=[ \t]|$)(?:[ \t]+(.*?))?[ \t]*$"
        )

    def _parse(self, lines: list[str]):
        """(chapter line index, chapter number, marks, list span or None), or None without a chapter line. Marks are
        (line index, kind, number or heading text, label) for each section and heading line after the chapter line;
        a section's label is its line up to the end of its number (with any prefix, such as WAC or §)."""
        ch = self._chapter(lines)
        if ch is None:
            return None
        ci, chapter, _rest = ch
        rx = self._section_re(chapter)
        marks: list[tuple[int, str, str, str]] = []
        for i in range(ci + 1, len(lines)):
            text = lines[i].rstrip("\n")
            m = rx.match(text)
            if m:
                end = m.end(1) + (text[m.end(1) : m.end(1) + 1] == ".")  # a full stop after the number is part of it
                marks.append((i, "section", m.group(1), text[:end].strip()))
            elif RE_HEADING.match(text) and len(text.strip()) <= HEADING_MAX:
                marks.append((i, "heading", " ".join(text.split()), ""))
        listing = None
        sections = [(i, n) for i, k, n, _ in marks if k == "section"]
        if sections:
            first_i, first_n = sections[0]
            again = next((i for i, n in sections[1:] if n == first_n), None)
            if again is not None:
                # the list starts with the first heading or section line after the chapter line and ends before the
                # headings that open the text
                k = next(j for j, m in enumerate(marks) if m[0] == again)
                while k > 0 and marks[k - 1][1] == "heading":
                    k -= 1
                listing = (min(first_i, marks[0][0]), marks[k][0])
        return ci, chapter, marks, listing

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        parsed = self._parse(lines)
        if parsed is None:
            return [Segment("front", text)] if text else []
        ci, chapter, marks, listing = parsed
        segs: list[Segment] = []
        if ci > 0:
            segs.append(Segment("front", "".join(lines[:ci])))
        body_marks = [m for m in marks if listing is None or m[0] >= listing[1]]
        head_end = body_marks[0][0] if body_marks else len(lines)
        title_end = listing[0] if listing is not None else head_end
        title = " ".join(
            " ".join(ln.split()) for ln in lines[ci:title_end] if ln.strip() and not RE_SECTIONS_LABEL.match(ln)
        )
        if listing is not None:  # the chapter line and its title, then the list
            segs.append(Segment("heading", "".join(lines[ci : listing[0]]), number=chapter))
            segs.append(Segment("heading", "".join(lines[listing[0] : head_end]), attrs={"listing": True}))
        else:
            segs.append(Segment("heading", "".join(lines[ci:head_end]), number=chapter))
        part = ""
        for k, (i, kind, value, label) in enumerate(body_marks):
            end = body_marks[k + 1][0] if k + 1 < len(body_marks) else len(lines)
            raw = "".join(lines[i:end])
            if kind == "heading":
                part = value
                segs.append(Segment("heading", raw, attrs={"part": value}))
                continue
            hp = " / ".join(x for x in (title, part) if x)
            segs.append(Segment("provision", raw, path=value, number=value, heading_path=hp, label=label))
        return segs

    def _sort_key(self, number: str, chapter: str, padded: bool) -> tuple:
        part = number[len(chapter) + 1 :]
        m = re.match(r"(\d+)([A-Za-z]?)(?:\.(\d+))?$", part)
        if not m:
            return (part,)
        digits, letter, sub = m.groups()
        main: str | int = digits if padded else int(digits)
        return (main, letter.upper(), int(sub) if sub else -1)

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        lines = lines_with_ends(text)
        parsed = self._parse(lines)
        if parsed is None:
            return ["no chapter line: the file must name its chapter (a line starting with the chapter's number)"]
        ci, chapter, marks, listing = parsed
        problems: list[str] = []
        body = [m for m in marks if listing is None or m[0] >= listing[1]]
        numbers = [n for _, kind, n, _ in body if kind == "section"]
        padded = any(n[len(chapter) + 1 :].startswith("0") for n in numbers)
        seen: set[str] = set()
        prev = None
        for n in numbers:
            if n in seen:
                problems.append(f"section {n} occurs twice")
            seen.add(n)
            key = self._sort_key(n, chapter, padded)
            if prev is not None and key <= prev[1] and n != prev[0]:
                problems.append(f"section {n} follows {prev[0]}: sections must rise")
            prev = (n, key)
        for k, (_i, kind, value, _label) in enumerate(body):
            if kind == "heading" and (k + 1 == len(body) or body[k + 1][1] != "section"):
                problems.append(f"heading {value!r} is not followed by a section")
        if listing is not None:
            listed = [n for i, kind, n, _ in marks if kind == "section" and listing[0] <= i < listing[1]]
            if listed != numbers:
                missing = [n for n in numbers if n not in listed]
                extra = [n for n in listed if n not in numbers]
                detail = []
                if missing:
                    detail.append(f"not listed: {', '.join(missing[:5])}")
                if extra:
                    detail.append(f"listed, not in the text: {', '.join(extra[:5])}")
                if not detail:
                    detail.append("the order differs")
                problems.append("the list of sections does not match the text (" + "; ".join(detail) + ")")
        return problems

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        if len(parts) != 1 or not re.fullmatch(r"\d+(?:\.\d+)+", parts[0]):
            return None
        out: list[str] = []
        for ln in body.splitlines()[1:]:
            m = RE_SUBSECTION.match(ln)
            if out and m:
                break
            if not out and m and m.group(1) == parts[0]:
                out.append(ln.strip())
            elif out:
                out.append(ln.strip())
        return "\n".join(x for x in out if x) or None
