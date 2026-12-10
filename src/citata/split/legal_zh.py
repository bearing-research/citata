"""Chinese legal numbering: 编, 分编, 章, 节 as headings; 条 as the provision; 款 and 项 as pinpoints inside it.

A provision is one article (第十条, 第十条之一). Its path is the article number in Chinese numerals, whatever the
text uses (第1条 is stored as 第一条, its `number` keeps 第1条), so one citation form fits every statute and the
citation parser, which turns Arabic article numbers into Chinese ones, always finds it. The path stays the same
across amendments that do not renumber. Paragraphs (款) and items (项)
are not stored separately: a citation such as 第十条第二款第三项 resolves to the article, and `pinpoint` picks the
paragraph or item out of its body.

Expected layout, as published by legislatures and regulators: each heading and each article starts a line;
an article number is followed by white space (usually an ideographic space) before its text.

Checks: articles run 1..N with no gap or repeat (第X条之Y after X, Y from 一); headings run from 1 within
their parent; no text stands between a heading and the next heading or article (it would be in no provision);
a table of contents (目录), if present, lists the same headings as the body.
"""

from __future__ import annotations

import re

from citata.numerals import CHARS, cn2int, int2cn
from citata.split import Segment, lines_with_ends

NUM = f"[{CHARS}0-9]+"
LEVELS = ("编", "分编", "章", "节")
RE_HEADING = re.compile(rf"^[ \t　]*第({NUM})(分编|编|章|节)(?:[ \t　]+(\S.*?))?[ \t　]*$")
RE_ARTICLE = re.compile(rf"^[ \t　]*(第({NUM})条(?:之({NUM}))?)[ \t　]")
RE_TOC = re.compile(r"^[ \t　]*目[ \t　]*录[ \t　]*$")
RE_ITEM = re.compile(rf"^[（(]({NUM})[）)]")
RE_PIN = re.compile(rf"^第({NUM})(款|项)$")


def _heading(line: str):
    m = RE_HEADING.match(line.rstrip("\n"))
    if not m or len(line) > 80 or line.rstrip().endswith(("。", "；", "：", "，")):
        return None
    try:
        n = cn2int(m.group(1))
    except ValueError:
        return None
    title = " ".join(x for x in (f"第{m.group(1)}{m.group(2)}", m.group(3)) if x)
    return LEVELS.index(m.group(2)), n, re.sub(r"[ \t　]+", " ", title)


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


class LegalZhProfile:
    name = "legal_zh"

    def _body_start(self, lines: list[str]) -> int:
        first = next((i for i, ln in enumerate(lines) if _article(ln)), None)
        if first is None:
            return len(lines)
        start, below = first, len(LEVELS)
        for i in range(first - 1, -1, -1):
            if not lines[i].strip():
                continue
            h = _heading(lines[i])
            if h and h[1] == 1 and h[0] < below:
                start, below = i, h[0]
            else:
                break
        return start

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        start = self._body_start(lines)
        segs: list[Segment] = []
        if start:
            segs.append(Segment("front", "".join(lines[:start])))
        stack: dict[int, str] = {}
        for ln in lines[start:]:
            h = _heading(ln)
            a = None if h else _article(ln)
            if h:
                level, n, title = h
                for lv in [lv for lv in stack if lv >= level]:
                    del stack[lv]
                stack[level] = title
                segs.append(Segment("heading", ln, number=str(n), attrs={"level": LEVELS[level], "n": n}))
            elif a:
                path, n, sub, written = a
                hp = " / ".join(stack[lv] for lv in sorted(stack))
                segs.append(
                    Segment("provision", ln, path=path, number=written, heading_path=hp, attrs={"n": n, "sub": sub})
                )
            elif segs:
                segs[-1].raw += ln
            else:
                segs.append(Segment("front", ln))
        return segs

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        problems = []
        prev_n, prev_sub = 0, 0
        for s in segments:
            if s.kind != "provision":
                continue
            n, sub = s.attrs["n"], s.attrs["sub"]
            if sub == 0:
                if n != prev_n + 1:
                    problems.append(f"article {s.path} follows article {prev_n}: expected {prev_n + 1}")
            elif n != prev_n or sub != prev_sub + 1:
                problems.append(f"article {s.path} out of order after article {prev_n}")
            prev_n, prev_sub = n, sub

        counters: dict[int, int] = {}
        body_headings = []
        for s in segments:
            if s.kind != "heading":
                continue
            level, n = LEVELS.index(s.attrs["level"]), s.attrs["n"]
            first, _, rest = s.raw.partition("\n")
            for lv in [lv for lv in counters if lv > level]:
                del counters[lv]
            if n != counters.get(level, 0) + 1:
                problems.append(f"heading {first.strip()} follows number {counters.get(level, 0)} at its level")
            if rest.strip():  # stored in no provision, so nothing could find it
                problems.append(f"text under heading {first.strip()} before its first article: {rest.strip()[:40]}")
            counters[level] = n
            body_headings.append(_heading(first))

        front = "".join(s.raw for s in segments if s.kind == "front")
        flines = lines_with_ends(front)
        toc_at = next((i for i, ln in enumerate(flines) if RE_TOC.match(ln)), None)
        if toc_at is not None:
            toc = [h for h in map(_heading, flines[toc_at + 1 :]) if h]
            levels = {h[0] for h in toc}
            want = [h for h in body_headings if h and h[0] in levels]
            if [h[2] for h in toc] != [h[2] for h in want]:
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
        # Paragraphs (款), each with the items (项) that follow it.
        kuan: list[tuple[str, list[str]]] = []
        for p in paras:
            if RE_ITEM.match(p) and kuan:
                kuan[-1][1].append(p)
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
