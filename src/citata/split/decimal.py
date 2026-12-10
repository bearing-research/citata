"""Decimal clause numbers, as in technical standards and codes: 3 (chapter), 3.1 (section), 3.1.2 (clause).

Each numbered line starts a node. A node that has numbered children is a heading; a node without children is
a provision whose path is its number. A heading that carries text of its own beyond its title line is also kept
as a provision. Chapters written as 1.0.1 (a zero for an unnamed section level) and appendices (附录A or
Appendix A, then A.0.1) are understood.

A line that starts with a bare integer is a chapter only if it is the next chapter number, reads like a title
(short, no closing punctuation), and is the last line with that bare number before the chapter's first clause
(n.1 or n.0.1); otherwise it is a numbered item inside the clause above (1 ...；2 ...), which is how codes write
lists. The last condition keeps a short list item such as "2 电子档案" in chapter 1 from being taken for chapter 2
when the real "2 术语" follows. A multi-part number is accepted only under a parent that exists.

Checks: chapters run 1..N, appendices A, B, ...; the children of every node run from 1 with no gap or repeat.
"""

from __future__ import annotations

import re

from citata.numerals import cn2int
from citata.split import Segment, lines_with_ends

RE_NUM = re.compile(r"^[ \t　]*(\d+(?:\.\d+)*|[A-Z](?:\.\d+)+)(?:[ \t　]+(\S.*?))?[ \t　]*$")
RE_APPENDIX = re.compile(r"^[ \t　]*(?:附录|Appendix|Annex)[ \t　]*([A-Z])(?:[ \t　]+(\S.*?))?[ \t　]*$")
RE_ITEM = re.compile(r"^[ \t　]*(\d+)[ \t　]+\S")
RE_PIN = re.compile(r"^第?(\d+|[一二三四五六七八九十]+)(款|项)?$")
CLOSERS = ("。", "；", "：", "，", ".", ";", ":", ",")


def _parts(num: str) -> tuple[str, ...]:
    return tuple(num.split("."))


class DecimalProfile:
    name = "decimal"

    def _parse(self, lines: list[str]):
        """Yield (line index, number, title) for each accepted numbered line."""
        known: set[tuple[str, ...]] = set()
        chapter, appendix = 0, ""
        out = []
        numbered = [(i, _parts(m.group(1))) for i, ln in enumerate(lines) if (m := RE_NUM.match(ln.rstrip("\n")))]

        def last_before_first_child(i: int, n: str) -> bool:
            for j, parts in numbered:
                if j <= i:
                    continue
                if len(parts) > 1 and parts[0] == n:
                    return True
                if parts == (n,):
                    return False
            return True

        for i, ln in enumerate(lines):
            text = ln.rstrip("\n")
            m = RE_APPENDIX.match(text)
            if m:
                key = (m.group(1),)
                known.add(key)
                appendix = m.group(1)
                out.append((i, m.group(1), text.strip(), True))
                continue
            m = RE_NUM.match(text)
            if not m:
                continue
            parts = _parts(m.group(1))
            title = m.group(2) or ""
            if len(parts) == 1:
                n = int(parts[0])
                if (
                    n == chapter + 1
                    and not appendix
                    and len(title) <= 40
                    and not title.endswith(CLOSERS)
                    and last_before_first_child(i, parts[0])
                ):
                    chapter = n
                    known.add(parts)
                    out.append((i, m.group(1), text.strip(), False))
                continue
            parent = parts[:-1]
            if parent in known or (parent[-1] == "0" and parent[:-1] in known):
                if parts[-1] == "0":
                    continue
                known.add(parts)
                out.append((i, m.group(1), text.strip(), False))
        return out

    def segments(self, text: str) -> list[Segment]:
        lines = lines_with_ends(text)
        nodes = self._parse(lines)
        numbers = [_parts(n[1]) for n in nodes]

        def parent_of(p: tuple[str, ...]) -> tuple[str, ...]:
            q = p[:-1]
            return q[:-1] if q and q[-1] == "0" else q

        parents = {parent_of(p) for p in numbers if len(p) > 1}
        segs: list[Segment] = []
        if not nodes or nodes[0][0] > 0:
            segs.append(Segment("front", "".join(lines[: nodes[0][0] if nodes else len(lines)])))
        titles: dict[tuple[str, ...], str] = {}
        for k, (i, num, title, _appendix) in enumerate(nodes):
            end = nodes[k + 1][0] if k + 1 < len(nodes) else len(lines)
            raw = "".join(lines[i:end])
            p = _parts(num)
            anc, q = [], parent_of(p) if len(p) > 1 else ()
            while q:
                if q in titles:
                    anc.append(titles[q])
                q = parent_of(q) if len(q) > 1 else ()
            hp = " / ".join(reversed(anc))
            has_body = len([x for x in raw.splitlines() if x.strip()]) > 1
            if p in parents:
                titles[p] = re.sub(r"[ \t　]+", " ", title)
                if not has_body:
                    segs.append(Segment("heading", raw, number=num))
                    continue
            elif not has_body and len(p) == 1:
                segs.append(Segment("heading", raw, number=num))  # an empty chapter: the check reports it
                continue
            segs.append(Segment("provision", raw, path=num, number=num, heading_path=hp, label=num))
        return segs

    def check(self, text: str, segments: list[Segment]) -> list[str]:
        problems = []
        children: dict[tuple[str, ...], list[str]] = {}
        for s in segments:
            if s.number is None:
                continue
            p = _parts(s.number)
            q = p[:-1]
            if q and q[-1] == "0":
                q = q[:-1]
            children.setdefault(q, []).append(p[-1])
        for parent, kids in children.items():
            digits = [k for k in kids if k.isdigit()]
            letters = [k for k in kids if not k.isdigit()]
            if [int(k) for k in digits] != list(range(1, len(digits) + 1)):
                where = ".".join(parent) or "the top level"
                problems.append(f"numbers under {where} run {', '.join(digits)}: expected 1..{len(digits)}")
            if letters and letters != [chr(ord("A") + i) for i in range(len(letters))]:
                problems.append(f"appendices run {', '.join(letters)}")
        for s in segments:
            if s.kind == "heading" and s.number and "." not in s.number and _parts(s.number) not in children:
                problems.append(f"chapter {s.number} has no clauses")
        return problems

    def pinpoint(self, body: str, parts: list[str]) -> str | None:
        if len(parts) != 1:
            return None
        m = RE_PIN.match(parts[0])
        if not m:
            return None
        try:
            n = cn2int(m.group(1))
        except ValueError:
            return None
        items: dict[int, str] = {}
        for ln in body.splitlines()[1:]:
            mi = RE_ITEM.match(ln)
            if mi:
                items.setdefault(int(mi.group(1)), ln.strip())
        return items.get(n)
