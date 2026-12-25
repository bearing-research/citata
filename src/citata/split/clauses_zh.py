"""Chinese rules with decimal clauses under named headings, as the stock exchanges publish theirs: 第九章 and 第三节 as
headings, 9.3.2 as the provision (chapter, section, clause), or 15.2 where the chapter has no sections.

A provision is one clause, its path the number (9.3.2), so 《title》第9.3.2条 and KEY#9.3.2 both find it. The clause's
text may follow the number directly or after white space. Paragraphs (款) and items (项) are pinpoints inside it, as
in legal_zh. The front matter, a table of contents included, ends at the 第一章 that the first clause stands under.

A line starts a clause only if its number is the next one due under the chapter and section it stands in. A line that
opens with some other number of that shape is left in the clause above and reported, unless a character directly after
it shows a cross-reference (第 9.3.2 条 wrapped at a line's end: 9.3.2条, 9.3.2、...) or no clause has such a number
(0.5). Where the number due is followed like a cross-reference, nothing tells which it is, and it is reported too.
Annexes after the last clause (附件, 附录) are provisions of their own, as in legal_zh.

Checks: chapters run 1..N and sections 1..N within their chapter; clauses run from 1 with no gap or repeat; every
chapter and section has a clause; no text stands between a heading and the next heading or clause; a table of contents, if
present, lists the same headings as the body.
"""

from __future__ import annotations

import re
from itertools import pairwise

from citata.numerals import cn2int
from citata.split import Segment, lines_with_ends
from citata.split.legal_zh import NUM, RE_TOC, _blank, _title, annex_path, pinpoint_paragraphs

RE_HEADING = re.compile(rf"^[ \t　]*第({NUM})(章|节)[ \t　]+(\S.*?)[ \t　]*$")
RE_CLAUSE = re.compile(r"^[ \t　]*(\d+(?:\.\d+){1,2})(?![\d.．%％])")
RE_CITED = re.compile(r"[条、至和或与]")  # directly after a number: a cross-reference wrapped at a line's end
RE_PAGE = re.compile(r"[ \t　.…·]*\d+$")  # a table of contents' page number
CLOSERS = ("。", "；", "：", "，", "、")
HEADING_MAX = 60


def _heading(line: str) -> tuple[str, int, str] | None:
    """(章 or 节, its number, its title with the label) of a heading line."""
    m = RE_HEADING.match(line.rstrip("\n"))
    if not m or len(line.strip()) > HEADING_MAX or line.rstrip().endswith(CLOSERS):
        return None
    try:
        return m.group(2), cn2int(m.group(1)), _title(f"第{m.group(1)}{m.group(2)}", m.group(3))
    except ValueError:
        return None


def _number(line: str) -> tuple[str, tuple[int, ...], int] | None:
    """(the number a line opens with, its parts, where it ends in the line)."""
    m = RE_CLAUSE.match(line)
    return (m.group(1), tuple(int(x) for x in m.group(1).split(".")), m.end()) if m else None


def _cut_annexes(segs: list[Segment]) -> list[Segment]:
    """The segments with what follows the last clause under an annex's title cut from it."""
    if not segs or segs[-1].kind != "provision":
        return segs
    last, lines = segs[-1], lines_with_ends(segs[-1].raw)
    out, last.raw = [*segs], lines[0]
    for before, ln in pairwise(lines):
        if path := annex_path(ln, None, _blank(before)):
            out.append(Segment("provision", ln, path=path))
        else:
            out[-1].raw += ln
    return out


class ClausesZhProfile:
    name = "clauses_zh"

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        first = next((i for i, ln in enumerate(lines) if (n := _number(ln)) and set(n[1]) == {1}), len(lines))
        opening = [i for i in range(first) if (h := _heading(lines[i])) and h[:2] == ("章", 1)]
        start = opening[-1] if opening else len(lines)
        segs = [Segment("front", "".join(lines[:start]))] if start else []
        chapter, section, clause = 0, 0, 0
        titles = {"章": "", "节": ""}
        for ln in lines[start:]:
            if h := _heading(ln):
                level, n, title = h
                titles[level] = title
                if level == "章":
                    chapter, section, titles["节"] = n, 0, ""
                else:
                    section = n
                clause = 0
                segs.append(Segment("heading", ln, number=str(n), attrs={"level": level, "n": n, "title": title}))
                continue
            number = _number(ln)
            due = (chapter, section, clause + 1) if section else (chapter, clause + 1)
            cited = bool(number and RE_CITED.match(ln, number[2]))
            if number and number[1] == due and not cited:
                clause += 1
                written = number[0]
                hp = " / ".join(t for t in titles.values() if t)
                segs.append(Segment("provision", ln, path=written, number=written, heading_path=hp, label=written))
                continue
            segs[-1].raw += ln
            if number and number[1][0] and (number[1] == due or not cited):
                segs[-1].attrs.setdefault("strays", []).append((number[0], ".".join(map(str, due))))
        return _cut_annexes(segs)

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        problems = []
        chapter = section = 0
        body = []
        for i, s in enumerate(segments):
            for found, due in s.attrs.get("strays", []):
                problems.append(f"a line starts with {found} where clause {due} was due")
            if s.kind != "heading":
                continue
            level, n, title = s.attrs["level"], s.attrs["n"], s.attrs["title"]
            body.append(title)
            due = (chapter if level == "章" else section) + 1
            if n != due:
                problems.append(f"heading {title} stands where number {due} was due")
            chapter, section = (n, 0) if level == "章" else (chapter, n)
            rest = s.raw.partition("\n")[2]
            if not _blank(rest):  # stored in no provision, so nothing could find it
                problems.append(f"text under heading {title} before its first clause: {rest.strip()[:40]}")
            below = segments[i + 1] if i + 1 < len(segments) else None
            if below is None or (below.kind == "heading" and not (level == "章" and below.attrs["level"] == "节")):
                problems.append(f"heading {title} has no clauses")

        front = [ln for s in segments if s.kind == "front" for ln in lines_with_ends(s.raw)]
        at = next((i for i, ln in enumerate(front) if RE_TOC.match(ln)), None)
        if at is not None:
            listed = [h[2] for ln in front[at + 1 :] if (h := _heading(RE_PAGE.sub("", ln.rstrip())))]
            if listed != body:
                differ = [t for t in listed if t not in body] + [t for t in body if t not in listed]
                problems.append(
                    f"the table of contents lists {len(listed)} headings and the body has {len(body)}, or their "
                    f"titles differ: {'; '.join(differ[:4])}"
                )
        return problems

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        paras = [p.strip() for p in body.splitlines() if p.strip()]
        if not paras:
            return None
        if m := RE_CLAUSE.match(paras[0]):
            paras[0] = paras[0][m.end() :].strip()
        return pinpoint_paragraphs(paras, parts)
