"""Chinese legal numbering: 编, 分编, 章, 节 as headings; 条 as the provision; 款 and 项 as pinpoints inside it.

A provision is one article (第十条, 第十条之一). Its path is the article number in Chinese numerals, whatever the
text uses (第1条 is stored as 第一条, its `number` keeps 第1条), so one citation form fits every statute and the
citation parser, which turns Arabic article numbers into Chinese ones, always finds it. The path stays the same
across amendments that do not renumber. Paragraphs (款) and items (项)
are not stored separately: a citation such as 第十条第二款第三项 resolves to the article, and `pinpoint` picks the
paragraph or item out of its body.

Expected layout, as published by legislatures and regulators: each heading and each article starts a line;
an article number is followed by white space (usually an ideographic space) before its text. A heading's title
may run onto the next one or two lines (a long title wrapped on the page): the line above is at least ten
characters long, and they are short, end in no punctuation, do not open with a bracket and are followed by an
article or another heading. Any other text under a heading fails the checks. Spaces set between the characters of a short title (总　　则) are
dropped from the heading path.

Annexes after the last article (a line that is 附件一, 附件, 附表二 or 附录1, perhaps followed by a title after a
colon or a note in brackets such as 附录（参见本准则第五十条）; a line 附：title; or, with no such marker, a short
title line directly above a table, as tax rate tables are printed) are provisions too, with the marker or the title
as their path (附件一, 附录1, 个人所得税税率表一（综合所得适用）), so they are not read as part of the last article.

Checks: articles run 1..N with no gap or repeat (第X条之Y after X, Y from 一); headings run from 1 within
their parent, or carry on from the last heading at their level under the previous parent (codes such as the
Civil Code number chapters through the whole book, or through a part); no text stands between a heading and the
next heading or article (it would be in no provision); a table of contents (目录), if present, lists the same
headings as the body.
"""

from __future__ import annotations

import re

from citata.numerals import CHARS, cn2int, int2cn
from citata.split import Segment, lines_with_ends

NUM = f"[{CHARS}0-9]+"
LEVELS = ("编", "分编", "章", "节")
RE_HEADING = re.compile(rf"^[ \t　]*第({NUM})(分编|编|章|节)(?:[ \t　]+(\S.*?))?[ \t　]*$")
RE_ARTICLE = re.compile(rf"^[ \t　]*(第({NUM})条(?:之({NUM}))?)[ \t　]")
RE_FUZE = re.compile(r"^[ \t　]*附[ \t　]*则[ \t　]*$")  # an unnumbered top-level heading: supplementary provisions
RE_TOC = re.compile(r"^[ \t　]*目[ \t　]*录[ \t　]*$")
RE_ITEM = re.compile(rf"^[（(]({NUM})[）)]")
RE_PIN = re.compile(rf"^第({NUM})(款|项)$")
RE_SUBITEM = re.compile(r"^(?:\d+[.．、](?!\d)|[（(]\d+[）)])")  # 1. or （1）, under an item
RE_ANNEX = re.compile(rf"^[ \t　]*(附件|附表|附录)[ \t　]*([{CHARS}0-9A-Z]*)[ \t　]*(?:[（(：:].{{0,60}})?$")
RE_ANNEX_COLON = re.compile(r"^[ \t　]*附[ \t　]*[：:][ \t　]*(\S.{0,40}?)[ \t　]*$")
RE_CJK_GAP = re.compile(r"(?<=[\u4e00-\u9fff])[ \t　]+(?=[\u4e00-\u9fff])")
CLOSERS = ("。", "；", "：", "，", "、", "！", "？", ".", ";", ":", ",")
RE_BLANK = re.compile(r"^[\s\u200b\u200c\u200d\u2060\ufeff]*$")  # zero-width characters count as blank
RE_TABLE_TITLE = re.compile(rf"表[{CHARS}0-9]*(?:[（(][^）)]*[）)])?$")
TITLE_MAX = 40  # a continuation line of a heading, or an annex title, is at most this long
WRAPPED_MIN = 10  # a heading line that wrapped is at least this long (the shortest seen in print is 11)


def _blank(text: str) -> bool:
    return bool(RE_BLANK.match(text))


def _title(label: str, text: str | None) -> str:
    """第一章 总则 from 第一章 and 总　　则: one space after the label, none between the title's characters."""
    text = RE_CJK_GAP.sub("", re.sub(r"[ \t　]+", " ", text or "").strip())
    return " ".join(x for x in (label, text) if x)


def _heading(line: str):
    """(level, number, title) of a heading line, or None. 附则 on its own line is a heading above every level,
    with no number."""
    if RE_FUZE.match(line.rstrip("\n")):
        return 0, None, "附则"
    m = RE_HEADING.match(line.rstrip("\n"))
    if not m or len(line) > 80 or line.rstrip().endswith(CLOSERS):
        return None
    try:
        n = cn2int(m.group(1))
    except ValueError:
        return None
    return LEVELS.index(m.group(2)), n, _title(f"第{m.group(1)}{m.group(2)}", m.group(3))


def _join_title(title: str, line: str) -> str:
    """A heading title with its wrapped continuation line appended (no space: Chinese text wraps anywhere)."""
    return title + RE_CJK_GAP.sub("", re.sub(r"[ \t　]+", " ", line.strip()))


def _short_title_line(line: str) -> bool:
    t = line.strip()
    return not _blank(t) and len(t) <= TITLE_MAX and not t.endswith(CLOSERS) and "\t" not in t


def _wraps(above: str, line: str) -> bool:
    """Whether `line` can be the rest of the title on the line above it: the line above is long enough to have
    wrapped, and this one is short, ends in no punctuation and does not open with a bracket (a note under a
    heading does; it is text in no provision, which the checks must see)."""
    return len(above.strip()) >= WRAPPED_MIN and _short_title_line(line) and not line.strip().startswith(("（", "("))


def annex_path(line: str, next_line: str | None, prev_blank: bool):
    """The path of an annex that starts at this line (after the last article), or None. A line with no 附 marker
    starts one only as a table's title: directly above a table, and either after a blank line or naming a table
    (…表, …表一（…）); otherwise it is the last article's own text, such as a line introducing its table."""
    m = RE_ANNEX.match(line.rstrip("\n"))
    if m:
        return m.group(1) + m.group(2)
    m = RE_ANNEX_COLON.match(line.rstrip("\n"))
    if m:
        return re.sub(r"[ \t　]+", "", m.group(1))
    if _short_title_line(line) and next_line is not None and "\t" in next_line:  # a titled table
        if prev_blank or RE_TABLE_TITLE.search(line.strip()):
            return re.sub(r"[ \t　]+", "", line.strip())
    return None


def _article(line: str):
    m = RE_ARTICLE.match(line)
    if not m:
        return None
    try:
        n, sub = cn2int(m.group(2)), (cn2int(m.group(3)) if m.group(3) else 0)
        path = f"第{int2cn(n)}条" + (f"之{int2cn(sub)}" if sub else "")
    except ValueError:  # not a numeral, or one no article has (第0条): body text, which the checks then see
        return None
    return path, n, sub, m.group(1)


def pinpoint_paragraphs(paras: list[str], parts: list[str]) -> str | None:
    """The paragraph (款) or item (项) that `parts` names among a provision's paragraphs, its number already taken off
    the first; None if there is none."""
    # Paragraphs (款), each with the items (项) that follow it.
    kuan: list[tuple[str, list[str]]] = []
    for p in paras:
        if RE_ITEM.match(p) and kuan:
            kuan[-1][1].append(p)
        elif RE_SUBITEM.match(p) and kuan and kuan[-1][1]:  # 目, the parts of the item above
            kuan[-1][1][-1] += "\n" + p
        else:
            kuan.append((p, []))
    k_index: int | None = None
    out: str | None = None
    for part in parts:
        m = RE_PIN.match(part)
        if not m:
            return None
        try:
            n = cn2int(m.group(1))
        except ValueError:  # 第万款: not a numeral
            return None
        kind = m.group(2)
        if kind == "款":
            if not 1 <= n <= len(kuan):
                return None
            k_index = n - 1
            out = "\n".join([kuan[k_index][0], *kuan[k_index][1]])
        else:
            if k_index is None:
                k_index = next((i for i, k in enumerate(kuan) if k[1]), None)
                if k_index is None:
                    return None
            items = kuan[k_index][1]
            if not 1 <= n <= len(items):
                return None
            out = items[n - 1]
    return out


class LegalZhProfile:
    name = "legal_zh"

    def _body_start(self, lines: list[str]) -> int:
        first = next((i for i, ln in enumerate(lines) if _article(ln)), None)
        if first is None:
            return len(lines)
        start, below = first, len(LEVELS)
        held: list[int] = []  # lines that are the rest of a wrapped title, if a first heading stands above them
        for i in range(first - 1, -1, -1):
            if _blank(lines[i]):
                continue
            h = _heading(lines[i])
            if h and h[1] == 1 and h[0] < below and self._wrapped(lines, i, held):
                start, below, held = i, h[0], []
            elif not h and len(held) < 2 and _short_title_line(lines[i]):
                held.insert(0, i)
            else:
                break
        return start

    @staticmethod
    def _wrapped(lines: list[str], heading: int, rest: list[int]) -> bool:
        """Whether the lines `rest` below a heading continue its title, each the line above it."""
        return all(_wraps(lines[a], lines[b]) for a, b in zip([heading, *rest], rest, strict=False))

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        start = self._body_start(lines)
        kinds = [
            None if i < start else ("h" if _heading(ln) else "a" if _article(ln) else None)
            for i, ln in enumerate(lines)
        ]
        last_article = max((i for i, k in enumerate(kinds) if k == "a"), default=len(lines))
        nonblank = [i for i, ln in enumerate(lines) if not _blank(ln)]
        after = {a: b for a, b in zip(nonblank, nonblank[1:], strict=False)}  # next non-blank line

        segs: list[Segment] = []
        if start:
            segs.append(Segment("front", "".join(lines[:start])))
        stack: dict[int, str] = {}
        title_open = False  # the last segment is a heading whose title may still run on
        for i in range(start, len(lines)):
            ln = lines[i]
            nxt = after.get(i)
            annex = (
                annex_path(ln, lines[nxt] if nxt is not None else None, i > 0 and _blank(lines[i - 1]))
                if i > last_article
                else None
            )
            if kinds[i] == "h":
                level, n, title = _heading(ln)
                for lv in [lv for lv in stack if lv >= level]:
                    del stack[lv]
                stack[level] = title
                segs.append(
                    Segment(
                        "heading",
                        ln,
                        number=None if n is None else str(n),
                        attrs={"level": LEVELS[level], "n": n, "title": title},
                    )
                )
                title_open = True
            elif kinds[i] == "a":
                path, n, sub, written = _article(ln)
                hp = " / ".join(stack[lv] for lv in sorted(stack))
                segs.append(
                    Segment(
                        "provision",
                        ln,
                        path=path,
                        number=written,
                        heading_path=hp,
                        attrs={"n": n, "sub": sub},
                        label=written,
                    )
                )
                title_open = False
            elif annex:
                segs.append(Segment("provision", ln, path=annex, number=annex, attrs={"annex": True}))
                title_open = False
            elif title_open and self._title_run(lines, nonblank, kinds, i):  # a wrapped heading title
                h = segs[-1]
                h.raw += ln
                level = LEVELS.index(h.attrs["level"])
                h.attrs["title"] = _join_title(stack[level], ln)
                stack[level] = h.attrs["title"]
                h.attrs["title_lines"] = h.attrs.get("title_lines", 1) + 1
            elif segs:
                segs[-1].raw += ln
                if not _blank(ln):
                    title_open = False
            else:
                segs.append(Segment("front", ln))
        return segs

    @staticmethod
    def _title_run(lines: list[str], nonblank: list[int], kinds: list, i: int) -> bool:
        """Whether line i continues the heading above: it and every non-blank line after it up to the next heading
        or article (at most two lines in all) can each be the rest of the line above (`_wraps`), and such a heading
        or article follows."""
        if _blank(lines[i]):
            return False
        at = nonblank.index(i)
        run = 0
        for above, j in zip(nonblank[at - 1 :], nonblank[at:], strict=False):
            if kinds[j]:
                return True
            run += 1
            if run > 2 or not _wraps(lines[above], lines[j]):
                return False
        return False

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        problems = []
        prev_n, prev_sub = 0, 0
        for s in segments:
            if s.kind != "provision" or s.attrs.get("annex"):
                continue
            n, sub = s.attrs["n"], s.attrs["sub"]
            if sub == 0:
                if n != prev_n + 1:
                    problems.append(f"article {s.path} follows article {prev_n}: expected {prev_n + 1}")
            elif n != prev_n or sub != prev_sub + 1:
                problems.append(f"article {s.path} out of order after article {prev_n}")
            prev_n, prev_sub = n, sub

        counters: dict[int, int] = {}  # the last number at each level under the current parent
        last: dict[int, int] = {}  # the last number at each level anywhere
        body_headings = []
        for s in segments:
            if s.kind != "heading":
                continue
            level, n = LEVELS.index(s.attrs["level"]), s.attrs["n"]
            title_lines = s.attrs.get("title_lines", 1)
            raw_lines = s.raw.split("\n")
            first, rest = raw_lines[0], "\n".join(raw_lines[title_lines:])
            for lv in [lv for lv in counters if lv > level]:
                del counters[lv]
            if n is None:  # 附则: no number to check
                body_headings.append((level, s.attrs["title"]))
                if not _blank(rest):
                    problems.append(f"text under heading {first.strip()} before its first article: {rest.strip()[:40]}")
                continue
            if level in counters:
                ok = n == counters[level] + 1
            else:  # the first at its level under a new parent: from 1, or on from the previous parent's last
                ok = n in (1, last.get(level, 0) + 1)
            if not ok:
                problems.append(f"heading {first.strip()} follows number {counters.get(level, 0)} at its level")
            if not _blank(rest):  # stored in no provision, so nothing could find it
                problems.append(f"text under heading {first.strip()} before its first article: {rest.strip()[:40]}")
            counters[level] = last[level] = n
            body_headings.append((level, s.attrs["title"]))

        front = "".join(s.raw for s in segments if s.kind == "front")
        flines = lines_with_ends(front)
        toc_at = next((i for i, ln in enumerate(flines) if RE_TOC.match(ln)), None)
        if toc_at is not None:
            toc: list[tuple[int, str]] = []
            rest = [ln for ln in flines[toc_at + 1 :] if not _blank(ln)]
            doc_title = next((ln.strip() for ln in flines if not _blank(ln)), "")
            for j, ln in enumerate(rest):
                h = _heading(ln)
                if h:
                    toc.append((h[0], h[2]))
                elif (
                    toc
                    and _short_title_line(ln)
                    and (_heading(rest[j + 1]) if j + 1 < len(rest) else ln.strip() != doc_title)
                ):
                    # a title wrapped in the table of contents too: a short line before the next entry, or at the
                    # end unless it repeats the document's title (printed again above the body).
                    toc[-1] = (toc[-1][0], _join_title(toc[-1][1], ln))
            levels = {h[0] for h in toc}
            want = [h for h in body_headings if h[0] in levels]
            if [h[1] for h in toc] != [h[1] for h in want]:
                problems.append(
                    f"the table of contents lists {len(toc)} headings and the body has {len(want)} "
                    "at those levels, or their titles differ"
                )
        return problems

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        paras = [p.strip() for p in body.splitlines() if p.strip()]
        if not paras:
            return None
        m = RE_ARTICLE.match(paras[0] + " ")
        if m:
            paras[0] = paras[0][m.end() :].strip() if m.end() <= len(paras[0]) else ""
        return pinpoint_paragraphs(paras, parts)
